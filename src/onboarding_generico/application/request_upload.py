"""Caso de uso: pedir una dirección nueva de subida para una ranura.

Las claves de subida son de una sola escritura, así que una captura distinta necesita una
clave nueva: tras una foto rechazada, o cuando un proveedor falla siempre con la misma
imagen. El tipo de contenido y el tamaño máximo son los de la ranura según el flujo, nunca
los que diga el cliente.

Cada ranura admite `MAX_UPLOAD_REQUESTS` direcciones por sesión. La petición que excede el
tope cierra los pasos que dependen de la ranura sin aceptar, como inconclusos, y responde
409: la sesión queda decidible y va, como mínimo, a revisión humana.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from secrets import token_hex
from typing import TYPE_CHECKING, Any, Final

from ..domain.enums import (
    ArtifactSlot,
    EventType,
    EvidenceKind,
    SessionState,
    StepState,
    Verdict,
)
from ..domain.session import EXPIRABLE_STATES, MAX_UPLOAD_REQUESTS, OnboardingSession
from ..domain.value_objects import Evidence, ProviderRef, SessionId, TenantId
from ..errors import DomainError, ValidationError
from ..observability import correlation_scope, get_logger
from .pending_audit import PendingAudit
from .start_session import UploadTarget
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:
    from ..container import Container

_logger = get_logger("application.request_upload")

#: Ventana en la que una prueba de vida consumida se considera todavía en evaluación.
_EVALUATION_GRACE: Final[timedelta] = timedelta(seconds=120)

UPLOAD_EXHAUSTED_CODE: Final[str] = "OG_UPLOAD_ATTEMPTS_EXHAUSTED"


@dataclass(frozen=True, slots=True)
class RequestUploadCommand:
    tenant_id: str
    session_id: str
    slot: str
    principal: str = "svc-requester"
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class RequestUploadResult:
    """Destino de carga y la clave que hay que declarar al registrar el objeto."""

    object_key: str
    target: UploadTarget

    def as_dict(self) -> dict[str, Any]:
        return {"object_key": self.object_key, **self.target.as_dict()}


def issue_upload(
    container: Container, tenant_id: TenantId, session: OnboardingSession, slot: ArtifactSlot
) -> RequestUploadResult:
    """Cuenta la dirección en la sesión, con control de versión, y la firma."""
    policy = session.upload_slot(slot)
    if policy is None:
        raise ValidationError("el flujo de la sesión no declara esa ranura", field="slot")
    key = f"sessions/{session.session_id.value}/{slot}-{token_hex(8)}"
    counted = session.record_upload_key(slot, key)
    ttl = container.settings.presign_ttl_seconds
    mime_types = tuple(str(m) for m in policy["mime_types"])
    max_bytes = int(policy["max_bytes"])
    upload = container.storage.presign_put(
        tenant_id, key, ttl_seconds=ttl, content_type=mime_types[0], max_bytes=max_bytes
    )
    container.sessions.save(counted, expected_version=session.version)
    return RequestUploadResult(
        object_key=key,
        target=UploadTarget(
            slot=str(slot),
            url=upload.url,
            required_headers=upload.required_headers,
            max_bytes=max_bytes,
            mime_types=mime_types,
            expires_in_seconds=ttl,
        ),
    )


class RequestUploadTarget:
    """Entrega una dirección nueva mientras la ranura no esté aceptada ni cerrada."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: RequestUploadCommand) -> RequestUploadResult:
        tenant_id = TenantId(command.tenant_id)
        session_id = SessionId(command.session_id)
        with correlation_scope(
            correlation_id=command.correlation_id,
            tenant_id=tenant_id.value,
            session_id=session_id.value,
        ):
            self._c.authorization.assert_authorized(
                command.principal, tenant_id, "session:submit_artifact"
            )
            assert_tenant_operational(self._c, tenant_id)
            session = self._c.sessions.get(tenant_id, session_id)
            session.assert_not_expired()
            if session.state not in EXPIRABLE_STATES:
                raise DomainError(
                    "la sesión ya no admite capturas nuevas", state=str(session.state)
                )
            slot = _coerce_slot(command.slot)
            if session.upload_slot(slot) is None:
                raise ValidationError("el flujo de la sesión no declara esa ranura", field="slot")
            if session.is_liveness_being_evaluated(within=_EVALUATION_GRACE):
                # Guardar ahora haría fallar el guardado del resultado que está por llegar.
                raise DomainError("la prueba de vida se está evaluando: reintente después")
            if session.uploads_exhausted(slot):
                raise DomainError("se agotaron las direcciones de subida de la ranura")
            if session.is_upload_closed(slot):
                raise DomainError("la ranura ya está aceptada: no admite otra captura")
            if session.upload_requests(slot) >= MAX_UPLOAD_REQUESTS:
                self._close(tenant_id, session, slot, command.principal)
                raise DomainError("se agotaron las direcciones de subida de la ranura")
            return issue_upload(self._c, tenant_id, session, slot)

    def _close(
        self, tenant_id: TenantId, session: OnboardingSession, slot: ArtifactSlot, principal: str
    ) -> None:
        """Cierra como inconclusos los pasos que ya no pueden completarse, y lo audita."""
        audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
        closed = session.mark_uploads_exhausted(slot)
        if closed.state is SessionState.CREATED:
            # Sin ningún artefacto registrado no habría camino desde `CREATED` a la decisión.
            closed = closed.transition_to(SessionState.COLLECTING)
        for index, step_id in enumerate(session.steps_blocked_by(slot)):
            evidence = None
            if index == 0:
                # Una sola evidencia inconclusa basta para que la decisión pida revisión.
                evidence = Evidence.create(
                    step_id=step_id,
                    kind=EvidenceKind.CAPTURE_QUALITY,
                    provider=ProviderRef("platform"),
                    verdict=Verdict.INCONCLUSIVE,
                    scores={"upload_attempts_exhausted": 1.0},
                )
            closed = closed.complete_step(
                step_id,
                state=StepState.INCONCLUSIVE,
                evidence=evidence,
                error_code=UPLOAD_EXHAUSTED_CODE,
            )
            audit.append(
                EventType.STEP_COMPLETED,
                actor=principal,
                attributes={"step_id": step_id, "upload_attempts_exhausted": True},
            )
        audit.commit(closed, expected_version=session.version)
        _logger.warning("direcciones de subida agotadas", slot=str(slot))


def _coerce_slot(value: str) -> ArtifactSlot:
    try:
        return ArtifactSlot(value.strip().upper())
    except ValueError as exc:
        raise ValidationError("ranura de artefacto desconocida", field="slot") from exc


__all__ = [
    "RequestUploadCommand",
    "RequestUploadResult",
    "RequestUploadTarget",
    "issue_upload",
]
