"""Códec compartido entre sesión/evento de auditoría y documento persistible.

Solo biblioteca estándar: lo usan los repositorios de DynamoDB y Firestore para
que ambos guarden y lean exactamente la misma forma. El documento resultante
es un diccionario de tipos JSON (`json.dumps` lo serializa sin perder
precisión: los `float` se escriben con su `repr` más corto que vuelve idéntico).

Reglas:

* Las fechas de la sesión se guardan en ISO 8601 UTC y deben ser con zona horaria.
* `AuditEvent.occurred_at` se guarda con el mismo texto ISO que usa
  `AuditEvent.create` para calcular el hash (conserva su desplazamiento).
* Los atributos del evento se guardan como JSON canónico en **texto**: así un
  almacén que convierta números (por ejemplo `1.0` a `1`) no rompe el hash.
* Un documento con otro `schema`, o de otro inquilino, nunca se interpreta.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ..domain.enums import (
    ArtifactSlot,
    Capability,
    DataClass,
    DocumentType,
    EventType,
    EvidenceKind,
    SessionState,
    StepState,
    Verdict,
)
from ..domain.events import AuditEvent, canonical_json
from ..domain.session import OnboardingSession, Step
from ..domain.value_objects import (
    Artifact,
    Evidence,
    FlowSpecRef,
    ObjectRef,
    ProviderRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from ..errors import ValidationError
from ..observability import tenant_scope_error

#: Versión del formato del documento. Cambiarla exige migración explícita.
SCHEMA_VERSION: int = 1


# --------------------------------------------------------------------------
# Auxiliares
# --------------------------------------------------------------------------


def _dt_out(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValidationError("fecha sin zona horaria: no se puede persistir", field="datetime")
    return value.astimezone(UTC).isoformat()


def _dt_in(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValidationError("fecha inválida en el documento", field="datetime")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValidationError("fecha sin zona horaria en el documento", field="datetime")
    return parsed


def _opt_dt_out(value: datetime | None) -> str | None:
    return None if value is None else _dt_out(value)


def _opt_dt_in(value: Any) -> datetime | None:
    return None if value is None else _dt_in(value)


def _json_clean(value: Any) -> Any:
    """Copia estricta a tipos JSON; rechaza lo que no se pueda reconstruir igual."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValidationError("número no finito en los atributos", field="attributes")
        return value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationError("clave no textual en los atributos", field="attributes")
            out[key] = _json_clean(item)
        return out
    if isinstance(value, list | tuple):
        return [_json_clean(item) for item in value]
    raise ValidationError("tipo no serializable en los atributos", field="attributes")


def _provider_out(provider: ProviderRef) -> dict[str, str]:
    return {"provider_id": provider.provider_id, "version": provider.version}


def _provider_in(doc: Mapping[str, Any]) -> ProviderRef:
    return ProviderRef(provider_id=doc["provider_id"], version=doc["version"])


def _opt_provider_in(doc: Mapping[str, Any] | None) -> ProviderRef | None:
    return None if doc is None else _provider_in(doc)


def _check_schema(doc: Mapping[str, Any]) -> None:
    if doc.get("schema") != SCHEMA_VERSION:
        raise ValidationError(
            "versión de esquema del documento desconocida", field="schema", found=doc.get("schema")
        )


def _missing_field(exc: KeyError) -> ValidationError:
    """Error de dominio para un campo obligatorio ausente; nombra el campo, no el documento."""
    name = str(exc.args[0]) if exc.args else "?"
    return ValidationError("falta un campo obligatorio en el documento", field=name)


def _step_out(step: Step) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "capability": str(step.capability),
        "depends_on": list(step.depends_on),
        "state": str(step.state),
        "provider": None if step.provider is None else _provider_out(step.provider),
        "attempts": step.attempts,
        "required": step.required,
        "evidence_id": step.evidence_id,
        "error_code": step.error_code,
        "started_at": _opt_dt_out(step.started_at),
        "finished_at": _opt_dt_out(step.finished_at),
    }


def _step_in(doc: Mapping[str, Any]) -> Step:
    return Step(
        step_id=doc["step_id"],
        capability=Capability(doc["capability"]),
        depends_on=tuple(doc["depends_on"]),
        state=StepState(doc["state"]),
        provider=_opt_provider_in(doc["provider"]),
        attempts=int(doc["attempts"]),
        required=bool(doc["required"]),
        evidence_id=doc["evidence_id"],
        error_code=doc["error_code"],
        started_at=_opt_dt_in(doc["started_at"]),
        finished_at=_opt_dt_in(doc["finished_at"]),
    )


def _artifact_out(artifact: Artifact) -> dict[str, Any]:
    return {
        "slot": str(artifact.slot),
        "ref": artifact.ref.as_dict(),
        "data_class": str(artifact.data_class),
        "captured_at": _dt_out(artifact.captured_at),
        "purgeable_from": _opt_dt_out(artifact.purgeable_from),
    }


def _artifact_in(doc: Mapping[str, Any]) -> Artifact:
    ref = doc["ref"]
    return Artifact(
        slot=ArtifactSlot(doc["slot"]),
        ref=ObjectRef(
            uri=ref["uri"],
            bucket=ref["bucket"],
            key=ref["key"],
            sha256=ref["sha256"],
            size_bytes=int(ref["size_bytes"]),
            content_type=ref["content_type"],
        ),
        data_class=DataClass(doc["data_class"]),
        captured_at=_dt_in(doc["captured_at"]),
        purgeable_from=_opt_dt_in(doc["purgeable_from"]),
    )


def _evidence_out(evidence: Evidence) -> dict[str, Any]:
    return {
        "evidence_id": evidence.evidence_id,
        "step_id": evidence.step_id,
        "kind": str(evidence.kind),
        "provider": _provider_out(evidence.provider),
        "verdict": str(evidence.verdict),
        "scores": {k: float(v) for k, v in evidence.scores.items()},
        "thresholds": {k: float(v) for k, v in evidence.thresholds.items()},
        "issued_at": _dt_out(evidence.issued_at),
        "supersedes": evidence.supersedes,
    }


def _evidence_in(doc: Mapping[str, Any]) -> Evidence:
    return Evidence(
        evidence_id=doc["evidence_id"],
        step_id=doc["step_id"],
        kind=EvidenceKind(doc["kind"]),
        provider=_provider_in(doc["provider"]),
        verdict=Verdict(doc["verdict"]),
        scores={k: float(v) for k, v in doc["scores"].items()},
        thresholds={k: float(v) for k, v in doc["thresholds"].items()},
        issued_at=_dt_in(doc["issued_at"]),
        supersedes=doc["supersedes"],
    )


# --------------------------------------------------------------------------
# API pública
# --------------------------------------------------------------------------


def session_to_document(session: OnboardingSession) -> dict[str, Any]:
    """Convierte la sesión completa en un documento de tipos JSON (`schema` 1).

    Incluye sujeto, pasos, artefactos, evidencias y `attributes` (con la atadura
    de la prueba de vida). Lanza `ValidationError` si algo no se puede guardar
    sin pérdida (fecha sin zona horaria, atributo no serializable).
    """
    return {
        "schema": SCHEMA_VERSION,
        "session_id": session.session_id.value,
        "tenant_id": session.tenant_id.value,
        "subject": session.subject.value,
        "country": session.country,
        "document_type": str(session.document_type),
        "tier": session.tier,
        "spec_ref": {
            "key": session.spec_ref.key,
            "version": session.spec_ref.version,
            "content_hash": session.spec_ref.content_hash,
        },
        "state": str(session.state),
        "version": session.version,
        "created_at": _dt_out(session.created_at),
        "expires_at": _opt_dt_out(session.expires_at),
        "steps": [_step_out(s) for s in session.steps],
        "artifacts": [_artifact_out(a) for a in session.artifacts],
        "evidences": [_evidence_out(e) for e in session.evidences],
        "external_ref": session.external_ref,
        "attributes": _json_clean(session.attributes),
    }


def session_from_document(doc: Mapping[str, Any], *, tenant_id: TenantId) -> OnboardingSession:
    """Reconstruye la sesión desde su documento.

    Lanza `ValidationError` si el `schema` es desconocido y `TenantIsolationError`
    si el documento pertenece a otro inquilino (sin revelar cuál).
    """
    _check_schema(doc)
    if doc.get("tenant_id") != tenant_id.value:
        raise tenant_scope_error(
            "el documento no pertenece al inquilino solicitado", tenant_id=tenant_id.value
        )
    try:
        return _session_from_fields(doc, tenant_id)
    except KeyError as exc:
        raise _missing_field(exc) from None


def _session_from_fields(doc: Mapping[str, Any], tenant_id: TenantId) -> OnboardingSession:
    spec = doc["spec_ref"]
    return OnboardingSession(
        session_id=SessionId(doc["session_id"]),
        tenant_id=tenant_id,
        subject=SubjectRef(doc["subject"]),
        country=doc["country"],
        document_type=DocumentType(doc["document_type"]),
        tier=doc["tier"],
        spec_ref=FlowSpecRef(
            key=spec["key"], version=spec["version"], content_hash=spec["content_hash"]
        ),
        state=SessionState(doc["state"]),
        version=int(doc["version"]),
        created_at=_dt_in(doc["created_at"]),
        expires_at=_opt_dt_in(doc["expires_at"]),
        steps=tuple(_step_in(s) for s in doc["steps"]),
        artifacts=tuple(_artifact_in(a) for a in doc["artifacts"]),
        evidences=tuple(_evidence_in(e) for e in doc["evidences"]),
        external_ref=doc["external_ref"],
        attributes=_json_clean(doc["attributes"]),
    )


def audit_event_to_document(event: AuditEvent) -> dict[str, Any]:
    """Convierte un evento de auditoría en documento (`schema` 1).

    `attributes_json` es el JSON canónico en texto; `occurred_at` es el texto
    ISO exacto que entró en el hash.
    """
    return {
        "schema": SCHEMA_VERSION,
        "event_id": event.event_id,
        "tenant_id": event.tenant_id,
        "session_id": event.session_id,
        "event_type": str(event.event_type),
        "actor": event.actor,
        "occurred_at": event.occurred_at.isoformat(),
        "sequence": event.sequence,
        "previous_hash": event.previous_hash,
        "event_hash": event.event_hash,
        "attributes_json": canonical_json(event.attributes),
    }


def audit_event_from_document(doc: Mapping[str, Any]) -> AuditEvent:
    """Reconstruye el evento de auditoría; `is_intact()` sigue siendo verdadero."""
    _check_schema(doc)
    try:
        return _audit_event_from_fields(doc)
    except KeyError as exc:
        raise _missing_field(exc) from None


def _audit_event_from_fields(doc: Mapping[str, Any]) -> AuditEvent:
    attributes = json.loads(doc["attributes_json"])
    if not isinstance(attributes, dict):
        raise ValidationError("atributos de evento inválidos", field="attributes_json")
    return AuditEvent(
        event_id=doc["event_id"],
        tenant_id=doc["tenant_id"],
        session_id=doc["session_id"],
        event_type=EventType(doc["event_type"]),
        actor=doc["actor"],
        occurred_at=datetime.fromisoformat(doc["occurred_at"]),
        sequence=int(doc["sequence"]),
        previous_hash=doc["previous_hash"],
        event_hash=doc["event_hash"],
        attributes=attributes,
    )


__all__ = [
    "SCHEMA_VERSION",
    "audit_event_from_document",
    "audit_event_to_document",
    "session_from_document",
    "session_to_document",
]
