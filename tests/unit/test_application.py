"""Pruebas de los casos de uso contra los adaptadores en memoria."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from offboarding_support import requested_long_ago, suspend
from provisioning_support import without_mrz
from test_flow_variants import _two_face_variants

from onboarding_generico.application import (
    AssignCaseCommand,
    HandleManualReview,
    PurgeCommand,
    PurgeTenantData,
    ResolveCaseCommand,
    ResolveDecision,
    ResolveDecisionCommand,
    StartLiveness,
    StartLivenessCommand,
    StartSession,
    StartSessionCommand,
    SubmitDocument,
    SubmitDocumentCommand,
    SubmitSelfie,
    SubmitSelfieCommand,
    SubmitSelfieResult,
)
from onboarding_generico.application.resolve_decision import _review_reasons
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.config import Settings
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.decision import Decision, DecisionReason
from onboarding_generico.domain.document_region import BoundingBox
from onboarding_generico.domain.enums import (
    Capability,
    DecisionIssuer,
    DecisionOutcome,
    DecisionSource,
    EventType,
    EvidenceKind,
    SessionState,
    StepState,
)
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import EXECUTABLE_CAPABILITIES, Step
from onboarding_generico.domain.value_objects import ObjectRef, SessionId, TenantId, utc_now
from onboarding_generico.errors import (
    AuditChainError,
    AuditSequenceConflictError,
    AuthorizationError,
    CapabilityNotProvisionedError,
    ConcurrencyError,
    DomainError,
    MrzParseError,
    NoApplicableFlowSpecError,
    ProviderUnavailableError,
    ValidationError,
)

#: Principal autorizado por `provision_demo_tenant` en el contenedor de prueba.
TEST_PRINCIPAL = "svc-requester"

#: Ejemplo canónico ICAO TD1 (ERIKSSON ANNA MARIA).
TD1_CANONICAL = (
    "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
)

CLAIMS = {
    "first_name": "ANNA MARIA",
    "last_name": "ERIKSSON",
    "id_number": "D23145890",
    "birth_date": "1974-08-12",
    "expiry_date": "2012-04-15",
    "issuing_state": "UTO",
    "nationality": "UTO",
    "sex": "F",
}


# --------------------------------------------------------------------------
# Ayudantes
# --------------------------------------------------------------------------


@pytest.fixture()
def settings(settings: Settings) -> Settings:
    """Con la aprobación automática encendida: aquí se prueba el flujo hasta APPROVED."""
    return dataclasses.replace(settings, document_face_auto_match=True)


def _start(container: Container, **overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "tenant_id": "acme",
        "subject_ref": "subj-1",
        "country": "MX",
        "document_type": "INE_2019",
        "principal": TEST_PRINCIPAL,
    }
    arguments.update(overrides)
    return StartSession(container).execute(StartSessionCommand(**arguments))


def _with_field_lines(text: str, claims: dict[str, Any]) -> str:
    """Agrega al OCR las líneas impresas de las que sale la zona del documento (ADR-0021)."""
    fields = ("id_number", "first_name", "last_name", "birth_date", "expiry_date")
    # Sin la línea de nombres de la MRZ: repetiría un campo y no habría zona del documento.
    kept = [line for line in text.split("\n") if "<<" not in line or any(map(str.isdigit, line))]
    return "\n".join([*kept, *(str(claims[name]) for name in fields if claims.get(name))])


def _submit_document(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    *,
    mrz_text: str = TD1_CANONICAL,
    claims: dict[str, Any] | None = None,
) -> Any:
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"imagen-frontal")
    extracted = dict(claims if claims is not None else CLAIMS)
    container.ocr.script(ref, _with_field_lines(mrz_text, extracted))
    container.mrz.script(ref, mrz_text)
    container.llm.script("MX/INE_2019", extracted)
    return SubmitDocument(container).execute(
        SubmitDocumentCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            slot="DOC_FRONT",
            object_key=key,
            sha256=digest,
            size_bytes=size,
            principal=TEST_PRINCIPAL,
        )
    )


def _submit_back(container: Container, tenant: TenantId, upload: Any, session_id: str) -> Any:
    """Envía el dorso: solo registra el artefacto, así que sirve como escritura concurrente."""
    key = f"sessions/{session_id}/DOC_BACK"
    _, digest, size = upload(container, tenant, key, b"imagen-dorso")
    return SubmitDocument(container).execute(
        _document_command(tenant, session_id, "DOC_BACK", key, digest, size)
    )


def _script_face_match(
    container: Container,
    tenant: TenantId,
    session_id: str,
    photo: Any,
    similarity: float,
) -> None:
    """Guioniza la comparación de la foto verificada contra el anverso aceptado."""
    document = container.sessions.get(tenant, SessionId(session_id)).document_image
    if document is not None:
        container.face_match.script(photo, document, similarity)


def _submit_selfie(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    *,
    liveness_score: float = 0.97,
    injection: bool = False,
    similarity: float = 0.93,
) -> Any:
    key = f"sessions/{session_id}/SELFIE"
    ref, digest, size = upload(container, tenant, key, b"selfie")
    liveness_session = StartLiveness(container).execute(
        StartLivenessCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    container.liveness.script(
        liveness_session.provider_session_id,
        score=liveness_score,
        injection_detected=injection,
        audited_image=ref,
    )
    _script_face_match(container, tenant, session_id, ref, similarity)
    return SubmitSelfie(container).execute(
        SubmitSelfieCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            object_key=key,
            sha256=digest,
            size_bytes=size,
            liveness_session_id=liveness_session.provider_session_id,
            principal=TEST_PRINCIPAL,
        )
    )


def _to_processing(container: Container, tenant: TenantId, session_id: str) -> None:
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(session.transition_to(SessionState.PROCESSING))


# --------------------------------------------------------------------------
# StartSession
# --------------------------------------------------------------------------


def test_start_session_resolves_freezes_and_emits_upload_targets(container: Container) -> None:
    result = _start(container)
    assert result.state == "CREATED"
    assert result.spec_key == "GLOBAL:Standard-eKYC-Latam"
    assert result.spec_hash.startswith("sha256:")
    slots = {target.slot for target in result.upload_targets}
    assert slots == {"DOC_FRONT", "DOC_BACK", "SELFIE"}
    assert all("token=" in target.url for target in result.upload_targets)


def test_start_session_freezes_the_spec_reference(container: Container) -> None:
    """Una republicación posterior no puede afectar a una sesión en vuelo."""
    result = _start(container)
    session = container.sessions.get(TenantId("acme"), SessionId(result.session_id))
    assert session.spec_ref.content_hash == result.spec_hash
    assert session.spec_ref.version == "1.0.0"


def test_start_session_requires_authorization(container: Container) -> None:
    with pytest.raises(AuthorizationError):
        _start(container, principal="intruso")


def test_start_session_rejects_unknown_country(container: Container) -> None:
    with pytest.raises(NoApplicableFlowSpecError):
        _start(container, country="FR")


def test_start_session_rejects_unknown_document_type(container: Container) -> None:
    with pytest.raises(ValidationError):
        _start(container, document_type="CEDULA_MARCIANA")


def test_start_session_fails_when_capability_is_not_provisioned(
    container: Container, tenant: TenantId
) -> None:
    other = TenantId("globex")
    container.config.register_tenant(other)
    container.authorization.grant(TEST_PRINCIPAL, other, "*")
    with pytest.raises(CapabilityNotProvisionedError) as excinfo:
        StartSession(container).execute(
            StartSessionCommand(
                tenant_id=other.value,
                subject_ref="s",
                country="MX",
                document_type="INE_2019",
                principal=TEST_PRINCIPAL,
            )
        )
    assert excinfo.value.details["missing_capabilities"]


def test_start_session_opens_the_audit_chain(container: Container, tenant: TenantId) -> None:
    result = _start(container)
    trail = container.sessions.audit_trail(tenant, SessionId(result.session_id))
    assert len(trail) == 1
    assert str(trail[0].event_type) == "SESSION_CREATED"
    verify_chain(trail)


def test_a_session_that_cannot_be_saved_leaves_neither_session_nor_event(
    container: Container, tenant: TenantId
) -> None:
    written: list[str] = []

    def _down(real: Any, event: Any) -> None:
        written.append(event.session_id)
        raise OSError("escritura caída")

    with _AuditWrites(container, "SESSION_CREATED", _down), pytest.raises(OSError):
        _start(container)
    assert container.sessions.list_session_ids(tenant) == ()
    assert container.sessions.audit_trail(tenant, SessionId(written[0])) == ()


# --------------------------------------------------------------------------
# SubmitDocument
# --------------------------------------------------------------------------


def test_submit_document_runs_the_document_pipeline(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    result = _submit_document(container, tenant, upload, session_id)
    assert result.recapture_required is False
    assert result.steps["document_alignment"] == "SUCCEEDED"
    assert result.steps["data_extraction_ocr"] == "SUCCEEDED"
    assert result.steps["semantic_extraction"] == "SUCCEEDED"
    assert result.steps["mrz_parse"] == "SUCCEEDED"
    assert result.mrz_valid is True
    assert result.discrepancies == ()
    assert len(result.evidence_ids) == 5


def test_submit_document_detects_cross_field_discrepancy(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """La MRZ dice una cosa y el LLM otra: se marca, no se decide aquí."""
    session_id = _start(container).session_id
    divergent = dict(CLAIMS, birth_date="1980-01-01")
    result = _submit_document(container, tenant, upload, session_id, claims=divergent)
    assert "birth_date" in result.discrepancies
    assert result.steps["cross_field_validation"] == "NEGATIVE"


def test_submit_document_reports_bad_mrz_check_digits(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    corrupted = TD1_CANONICAL.replace("D231458907", "D231458908")
    result = _submit_document(container, tenant, upload, session_id, mrz_text=corrupted)
    assert result.mrz_valid is False
    assert "document_number" in result.mrz_failed_checks
    assert result.steps["mrz_parse"] == "NEGATIVE"


def test_submit_document_rejects_unknown_object(container: Container) -> None:
    session_id = _start(container).session_id
    with pytest.raises(ValidationError):
        SubmitDocument(container).execute(
            SubmitDocumentCommand(
                tenant_id="acme",
                session_id=session_id,
                slot="DOC_FRONT",
                object_key="sessions/x/DOC_FRONT",
                sha256="a" * 64,
                principal=TEST_PRINCIPAL,
            )
        )


def test_submit_document_rejects_unknown_slot(container: Container) -> None:
    session_id = _start(container).session_id
    with pytest.raises(ValidationError):
        SubmitDocument(container).execute(
            SubmitDocumentCommand(
                tenant_id="acme",
                session_id=session_id,
                slot="DOC_LATERAL",
                object_key="k",
                sha256="a" * 64,
                principal=TEST_PRINCIPAL,
            )
        )


def test_submit_document_requests_recapture_on_poor_quality(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.ports.imaging import AlignmentResult

    session_id = _start(container).session_id
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"imagen-borrosa")
    container.alignment.script(
        ref,
        AlignmentResult(aligned=ref, detected=True, sharpness=0.10, glare=0.80, resolution_px=300),
    )
    result = SubmitDocument(container).execute(
        SubmitDocumentCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            slot="DOC_FRONT",
            object_key=key,
            sha256=digest,
            size_bytes=size,
            principal=TEST_PRINCIPAL,
        )
    )
    assert result.recapture_required is True
    assert result.steps["document_alignment"] == "NEGATIVE"


def test_submit_document_stores_claims_encrypted(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Los atributos de identidad se persisten cifrados con el AAD del tenant."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    stored = container.idempotency.result_for(tenant, "claims", session_id)
    assert stored is not None
    assert "D23145890" not in str(stored)
    decrypted = container.cipher.decrypt_item(
        tenant, dict(stored["encrypted"]), record_id=session_id
    )
    assert decrypted["id_number"] == "D23145890"


def test_submit_document_keeps_the_audit_chain_intact(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    verify_chain(trail)
    assert len(trail) >= 6
    assert "ERIKSSON" not in str([event.attributes for event in trail])


# --------------------------------------------------------------------------
# SubmitSelfie
# --------------------------------------------------------------------------


def test_submit_selfie_runs_liveness_then_face_match(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _submit_selfie(container, tenant, upload, session_id)
    assert result.liveness_passed is True
    assert result.matched is True
    assert result.grey_band is False
    assert result.steps["liveness_check"] == "SUCCEEDED"
    assert result.steps["biometric_matching"] == "SUCCEEDED"


def test_failed_liveness_skips_face_match(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Comparar contra una presentación de ataque produce datos engañosos."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _submit_selfie(container, tenant, upload, session_id, liveness_score=0.20)
    assert result.liveness_passed is False
    assert "biometric_matching" not in result.steps
    assert result.similarity == 0.0


def test_injection_detected_fails_liveness_even_with_high_score(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _submit_selfie(
        container, tenant, upload, session_id, liveness_score=0.99, injection=True
    )
    assert result.injection_detected is True
    assert result.liveness_passed is False


def test_grey_band_similarity_is_inconclusive(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _submit_selfie(container, tenant, upload, session_id, similarity=0.78)
    assert result.grey_band is True
    assert result.matched is False
    assert result.steps["biometric_matching"] == str(StepState.INCONCLUSIVE)


class _SpyFaceMatch:
    """Cuenta las comparaciones: la selfie sin foto verificada no debe llegar a comparar."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls = 0

    def compare(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return self._inner.compare(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _submit_selfie_without_reference(
    container: Container, tenant: TenantId, upload: Any, session_id: str
) -> tuple[Any, _SpyFaceMatch]:
    """Liveness superado, pero el proveedor no entrega foto de referencia."""
    key = f"sessions/{session_id}/SELFIE"
    ref, digest, size = upload(container, tenant, key, b"selfie")
    started = StartLiveness(container).execute(
        StartLivenessCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    container.liveness.script(started.provider_session_id, score=0.97)
    container.face_match.script(ref, ref, 0.99)  # lo que daría comparar la selfie consigo misma
    _script_face_match(container, tenant, session_id, ref, 0.99)
    spy = _SpyFaceMatch(container.face_match)
    object.__setattr__(container, "face_match", spy)
    result = SubmitSelfie(container).execute(
        SubmitSelfieCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            object_key=key,
            sha256=digest,
            size_bytes=size,
            liveness_session_id=started.provider_session_id,
            principal=TEST_PRINCIPAL,
        )
    )
    return result, spy


def test_passed_liveness_without_reference_photo_does_not_compare(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result, spy = _submit_selfie_without_reference(container, tenant, upload, session_id)
    assert result.liveness_passed is True
    assert spy.calls == 0
    assert result.matched is False
    assert result.similarity == 0.0
    assert result.steps["biometric_matching"] == str(StepState.NEGATIVE)


def test_final_decision_never_approves_without_a_verified_reference_photo(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.decision import DecisionEngine, DecisionThresholds
    from onboarding_generico.domain.enums import DecisionIssuer

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie_without_reference(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)

    stored = container.sessions.get(tenant, SessionId(session_id))
    decision = DecisionEngine(DecisionThresholds(), issuer=DecisionIssuer.MIDDLEWARE).evaluate(
        stored.evidences
    )
    assert decision.outcome is not DecisionOutcome.APPROVED
    assert "FACE_NO_MATCH" in decision.reason_codes

    result = ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    assert "FACE_NO_MATCH" in [r["code"] for r in result.reasons]


def test_reference_photo_is_registered_with_the_same_purge_date_as_the_selfie(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot, DataClass

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    selfie = session.artifact(ArtifactSlot.SELFIE)
    reference = session.artifact(ArtifactSlot.LIVENESS_REFERENCE)
    assert selfie is not None and reference is not None
    assert reference.data_class is DataClass.BIOMETRIC
    assert reference.purgeable_from is not None and selfie.purgeable_from is not None
    # Las dos fechas salen de la misma duración (86 400 s); se toleran segundos de diferencia.
    assert abs((reference.purgeable_from - selfie.purgeable_from).total_seconds()) < 5
    # La marca de uso único sigue puesta y la versión avanzó sin romper el bloqueo optimista.
    assert session.attributes["liveness"]["consumed"] is True


def test_purge_deletes_the_reference_photo(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    reference = container.sessions.get(tenant, SessionId(session_id)).artifact(
        ArtifactSlot.LIVENESS_REFERENCE
    )
    assert reference is not None and container.storage.exists(tenant, reference.ref)
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(session.transition_to(SessionState.EXPIRED))
    PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, session_id=session_id)
    )
    assert container.storage.exists(tenant, reference.ref) is False


def test_client_cannot_upload_the_reference_slot(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot

    started = _start(container)
    session_id = started.session_id
    assert "LIVENESS_REFERENCE" not in [t.slot for t in started.upload_targets]
    key = f"sessions/{session_id}/LIVENESS_REFERENCE"
    _, digest, size = upload(container, tenant, key, b"foto-falsa")
    with pytest.raises(ValidationError):
        SubmitDocument(container).execute(
            SubmitDocumentCommand(
                tenant_id=tenant.value,
                session_id=session_id,
                slot="LIVENESS_REFERENCE",
                object_key=key,
                sha256=digest,
                size_bytes=size,
                principal=TEST_PRINCIPAL,
            )
        )
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.artifact(ArtifactSlot.LIVENESS_REFERENCE) is None


def test_selfie_artifact_has_purge_date(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    selfie = session.artifact(ArtifactSlot.SELFIE)
    assert selfie is not None
    assert selfie.purgeable_from is not None


def _selfie_command(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    liveness_session_id: str | None,
) -> SubmitSelfieCommand:
    key = f"sessions/{session_id}/SELFIE"
    ref, digest, size = upload(container, tenant, key, b"selfie")
    _script_face_match(container, tenant, session_id, ref, 0.93)
    return SubmitSelfieCommand(
        tenant_id=tenant.value,
        session_id=session_id,
        object_key=key,
        sha256=digest,
        size_bytes=size,
        liveness_session_id=liveness_session_id,
        principal=TEST_PRINCIPAL,
    )


def _delete_upload(container: Container, tenant: TenantId, key: str) -> None:
    """Borra la carpeta de la sesión, con la subida `key` dentro."""
    folder = key.rsplit("/", 1)[0]
    assert container.storage.delete_prefix(tenant, f"{folder}/") >= 1


@pytest.mark.parametrize(
    "key",
    [
        "sessions/{sid}/SIN-CARGA",
        "sessions/{sid}/DOC_FRONT",
        "sessions/{sid}/otra/SELFIE",
        "sessions/{sid}/SELFIE-2",
        "sessions/{other}/SELFIE",
        "tenants/globex/sessions/{sid}/SELFIE",
        "sessions/{sid}/../{sid}/SELFIE",
    ],
)
def test_selfie_key_must_be_the_selfie_slot_of_this_session(
    container: Container, tenant: TenantId, upload: Any, key: str
) -> None:
    session_id = _start(container).session_id
    other = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    good = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    bad = dataclasses.replace(good, object_key=key.format(sid=session_id, other=other))
    with pytest.raises(ValidationError) as caught:
        SubmitSelfie(container).execute(bad)
    assert caught.value.details["field"] == "object_key"
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is False


class _TwoBuckets:
    """Almacén en memoria que exige el depósito que corresponde a la ranura de cada clave."""

    def __init__(self, real: Any, biometrics: str) -> None:
        self._real = real
        self._biometrics = biometrics

    def _map(self, ref: Any) -> Any:
        slot = ref.key.rsplit("/", 1)[-1].split("-", 1)[0]
        expected = self._biometrics if slot == "SELFIE" else self._real.bucket
        assert ref.bucket == expected, ref.key
        return ObjectRef.build(
            scheme="mem",
            bucket=self._real.bucket,
            key=ref.key,
            sha256=ref.sha256,
            size_bytes=ref.size_bytes,
            content_type=ref.content_type,
        )

    def exists(self, tenant_id: TenantId, ref: Any) -> Any:
        return self._real.exists(tenant_id, self._map(ref))

    def get(self, tenant_id: TenantId, ref: Any) -> Any:
        return self._real.get(tenant_id, self._map(ref))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_selfie_reference_points_to_the_biometrics_bucket(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    settings = dataclasses.replace(container.settings, biometrics_bucket="og-test-biometrics")
    object.__setattr__(container, "settings", settings)
    object.__setattr__(container, "storage", _TwoBuckets(container.storage, "og-test-biometrics"))
    SubmitSelfie(container).execute(command)
    selfie = container.sessions.get(tenant, SessionId(session_id)).artifact(ArtifactSlot.SELFIE)
    assert selfie is not None and selfie.ref.bucket == "og-test-biometrics"


def _start_liveness(container: Container, tenant: TenantId, session_id: str) -> Any:
    return StartLiveness(container).execute(
        StartLivenessCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )


def test_start_liveness_binds_the_id_to_the_session(container: Container, tenant: TenantId) -> None:
    session_id = _start(container).session_id
    started = _start_liveness(container, tenant, session_id)
    assert started.provider_session_id
    assert started.client_token
    assert started.expires_in_seconds > 0
    session = container.sessions.get(tenant, SessionId(session_id))
    assert session.attributes["liveness"]["provider_session_id"] == started.provider_session_id
    assert session.attributes["liveness"]["consumed"] is False
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert started.client_token not in str([event.attributes for event in trail])


class _AuditWrites:
    """Interviene las escrituras que llevan un evento del tipo dado, por cualquiera de las vías."""

    def __init__(self, container: Container, kind: str, before: Any) -> None:
        self._container = container
        self._real = container.sessions
        self._kind = kind
        self._before = before

    def __enter__(self) -> _AuditWrites:
        object.__setattr__(self._container, "sessions", self)
        return self

    def __exit__(self, *exc: object) -> None:
        object.__setattr__(self._container, "sessions", self._real)

    def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
        for event in events:
            if str(event.event_type) == self._kind:
                self._before(self._real, event)
        return self._real.save_with_audit(session, events, **kwargs)

    def append_audit_event(self, event: Any) -> Any:
        if str(event.event_type) == self._kind:
            self._before(self._real, event)
        return self._real.append_audit_event(event)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _audit_write_fails(real: Any, event: Any) -> None:
    raise OSError("escritura caída")


def _sequence_always_taken(real: Any, event: Any) -> None:
    raise AuditSequenceConflictError("secuencia ocupada", sequence=event.sequence)


def test_start_liveness_that_cannot_be_saved_leaves_the_session_unbound(
    container: Container, tenant: TenantId
) -> None:
    session_id = _start(container).session_id
    real = container.sessions
    before = real.get(tenant, SessionId(session_id))
    down = _AuditWrites(container, "LIVENESS_SESSION_CREATED", _audit_write_fails)
    with down, pytest.raises(OSError):
        _start_liveness(container, tenant, session_id)
    assert real.get(tenant, SessionId(session_id)) == before
    trail = real.audit_trail(tenant, SessionId(session_id))
    assert [str(e.event_type) for e in trail] == ["SESSION_CREATED"]
    verify_chain(trail)


def test_start_liveness_retries_once_when_the_audit_sequence_is_taken(
    container: Container, tenant: TenantId
) -> None:
    session_id = _start(container).session_id
    occupied: list[int] = []

    def _another_writer_first(real: Any, event: Any) -> None:
        if not occupied:
            occupied.append(event.sequence)
            trail = real.audit_trail(tenant, SessionId(session_id))
            chain = AuditChain(tenant.value, session_id, trail)
            real.append_audit_event(
                chain.append(EventType.ARTIFACT_REGISTERED, actor="otro", attributes={})
            )

    with _AuditWrites(container, "LIVENESS_SESSION_CREATED", _another_writer_first):
        started = _start_liveness(container, tenant, session_id)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["provider_session_id"] == started.provider_session_id
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert [str(e.event_type) for e in trail] == [
        "SESSION_CREATED",
        "ARTIFACT_REGISTERED",
        "LIVENESS_SESSION_CREATED",
    ]
    verify_chain(trail)


def test_start_liveness_answers_409_and_changes_nothing_if_the_sequence_stays_taken(
    container: Container, tenant: TenantId
) -> None:
    session_id = _start(container).session_id
    before = container.sessions.get(tenant, SessionId(session_id))
    taken = _AuditWrites(container, "LIVENESS_SESSION_CREATED", _sequence_always_taken)
    with taken, pytest.raises(AuditSequenceConflictError) as excinfo:
        _start_liveness(container, tenant, session_id)
    assert excinfo.value.http_status == 409
    assert excinfo.value.code == "OG_AUDIT_SEQUENCE_CONFLICT"
    assert container.sessions.get(tenant, SessionId(session_id)) == before
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert [str(e.event_type) for e in trail] == ["SESSION_CREATED"]
    verify_chain(trail)


def test_start_liveness_requires_authorization(container: Container, tenant: TenantId) -> None:
    session_id = _start(container).session_id
    with pytest.raises(AuthorizationError):
        StartLiveness(container).execute(
            StartLivenessCommand(tenant_id=tenant.value, session_id=session_id, principal="intruso")
        )


def test_start_liveness_rejects_a_terminal_session(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)
    ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)


def test_selfie_without_liveness_session_id_is_rejected(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, None)
    with pytest.raises(ValidationError) as caught:
        SubmitSelfie(container).execute(command)
    assert caught.value.details["field"] == "liveness_session_id"


def test_selfie_without_any_binding_is_rejected(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    other = _start(container, subject_ref="subj-2").session_id
    foreign = _start_liveness(container, tenant, other).provider_session_id
    command = _selfie_command(container, tenant, upload, session_id, foreign)
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)


def test_selfie_with_invented_liveness_session_id_is_rejected(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, "liv-inventado-999")
    with pytest.raises(ValidationError) as caught:
        SubmitSelfie(container).execute(command)
    assert "liv-inventado-999" not in caught.value.message


def test_selfie_with_liveness_of_another_onboarding_is_rejected(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    mine = _start(container).session_id
    other = _start(container, subject_ref="subj-2").session_id
    _start_liveness(container, tenant, mine)
    foreign = _start_liveness(container, tenant, other).provider_session_id
    command = _selfie_command(container, tenant, upload, mine, foreign)
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)
    # La sesión ajena conserva su atadura intacta y sin consumir.
    other_session = container.sessions.get(tenant, SessionId(other))
    assert other_session.attributes["liveness"]["consumed"] is False


def test_selfie_with_liveness_of_another_tenant_is_rejected(
    container: Container, tenant: TenantId, other_tenant: TenantId, upload: Any
) -> None:
    provision_demo_tenant(container, other_tenant, principal=TEST_PRINCIPAL)
    mine = _start(container).session_id
    theirs = _start(container, tenant_id=other_tenant.value).session_id
    _start_liveness(container, tenant, mine)
    foreign = _start_liveness(container, other_tenant, theirs).provider_session_id
    command = _selfie_command(container, tenant, upload, mine, foreign)
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)


def test_selfie_rejects_a_reused_liveness_session_id(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    assert SubmitSelfie(container).execute(command).liveness_passed is True
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)


def test_liveness_id_is_consumed_before_the_provider_is_called(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    seen: dict[str, Any] = {}
    original = container.liveness.get_result

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen["consumed"] = container.sessions.get(tenant, SessionId(session_id)).attributes[
            "liveness"
        ]["consumed"]
        return original(*args, **kwargs)

    container.liveness.get_result = spy  # type: ignore[method-assign]
    SubmitSelfie(container).execute(command)
    assert seen["consumed"] is True
    final = container.sessions.get(tenant, SessionId(session_id))
    assert final.attributes["liveness"]["consumed"] is True


def test_rebinding_replaces_the_previous_liveness_session(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    first = _start_liveness(container, tenant, session_id)
    second = _start_liveness(container, tenant, session_id)
    assert first.provider_session_id != second.provider_session_id
    stale = _selfie_command(container, tenant, upload, session_id, first.provider_session_id)
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(stale)
    fresh = _selfie_command(container, tenant, upload, session_id, second.provider_session_id)
    assert SubmitSelfie(container).execute(fresh).liveness_passed is True


def test_concurrent_submissions_with_the_same_id_only_one_wins(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    barrier = threading.Barrier(2)
    outcomes: list[object] = []

    def attempt() -> None:
        barrier.wait()
        try:
            outcomes.append(SubmitSelfie(container).execute(command))
        except (ValidationError, ConcurrencyError) as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(isinstance(o, SubmitSelfieResult) for o in outcomes) == 1
    assert len(outcomes) == 2


def test_missing_upload_does_not_burn_the_liveness_id(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    good = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    _delete_upload(container, tenant, good.object_key)
    with pytest.raises(ValidationError) as caught:
        SubmitSelfie(container).execute(good)
    assert caught.value.details["field"] == "object_key"
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is False
    upload(container, tenant, good.object_key, b"selfie")
    assert SubmitSelfie(container).execute(good).liveness_passed is True


def test_invalid_id_does_not_reveal_whether_the_upload_exists(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _start_liveness(container, tenant, session_id)
    good = _selfie_command(container, tenant, upload, session_id, "liv-inventado")
    missing_id = _start(container).session_id
    missing = _selfie_command(container, tenant, upload, missing_id, "liv-inventado")
    _delete_upload(container, tenant, missing.object_key)
    for command in (good, missing):
        with pytest.raises(ValidationError) as caught:
            SubmitSelfie(container).execute(command)
        assert caught.value.details["field"] == "liveness_session_id"


def test_concurrent_selfie_during_document_processing_keeps_the_id_consumed(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """`SubmitDocument` guardaba una copia vieja y revertía `consumed` a False.

    La selfie concurrente se simula guardando el consumo directo en el repositorio: por la vía
    normal se rechazaría, porque el documento aún no cerró sus pasos.
    """
    session_id = _start(container).session_id
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    real_ocr = container.ocr
    fired: list[bool] = []

    class _Hook:
        def __getattr__(self, name: str) -> Any:
            attr = getattr(real_ocr, name)
            if name == "script" or not callable(attr):
                return attr

            def wrapper(*args: Any, **kwargs: Any) -> Any:
                if not fired:
                    fired.append(True)
                    current = container.sessions.get(tenant, SessionId(session_id))
                    container.sessions.save(
                        current.consume_liveness_session(started.provider_session_id),
                        expected_version=current.version,
                    )  # consumo concurrente
                return attr(*args, **kwargs)

            return wrapper

    object.__setattr__(container, "ocr", _Hook())
    try:
        with pytest.raises(ConcurrencyError):
            _submit_document(container, tenant, upload, session_id)
    finally:
        object.__setattr__(container, "ocr", real_ocr)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is True
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)


# --------------------------------------------------------------------------
# ResolveDecision
# --------------------------------------------------------------------------


def test_decision_on_a_clean_case(container: Container, tenant: TenantId, upload: Any) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)

    result = ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    # El tenant está configurado como SIGNALS_ONLY por defecto.
    assert result.outcome == str(DecisionOutcome.SIGNALS_ONLY)
    assert result.issuer == "SIGNALS_ONLY"
    assert result.state == str(SessionState.RETAINED)
    assert result.evidence_manifest.startswith("sha256:")
    assert result.review_case_id is None


def test_decision_opens_a_review_case_on_grey_band(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id, similarity=0.78)
    _to_processing(container, tenant, session_id)

    result = ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    assert result.review_case_id is not None
    assert result.state == str(SessionState.PENDING_REVIEW)
    assert "FACE_GREY_BAND" in [r["code"] for r in result.reasons]


def test_decision_publishes_an_integration_event(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)
    ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )
    events = container.events.published_for(tenant, session_id)
    assert len(events) == 1
    assert events[0].event_type == "og.session.decided"
    assert events[0].ordering_key == f"{tenant.value}/{session_id}"


def test_only_one_decision_per_session(container: Container, tenant: TenantId, upload: Any) -> None:
    """Invariante I5: una segunda decisión exige re-verificación."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)
    command = ResolveDecisionCommand(
        tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
    )
    ResolveDecision(container).execute(command)
    with pytest.raises(DomainError):
        ResolveDecision(container).execute(command)


def test_decision_requires_an_intact_audit_chain(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from dataclasses import replace

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)

    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    tampered = replace(trail[0], actor="atacante")
    container.sessions._audit[(tenant.value, session_id)][0] = tampered

    from onboarding_generico.errors import AuditChainError

    with pytest.raises(AuditChainError):
        ResolveDecision(container).execute(
            ResolveDecisionCommand(
                tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
            )
        )


# --------------------------------------------------------------------------
# Revisión humana
# --------------------------------------------------------------------------


def test_manual_review_assign_and_resolve(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id, similarity=0.78)
    _to_processing(container, tenant, session_id)
    ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )

    review = HandleManualReview(container)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read", "review:resolve"])
    case = review.assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is not None
    assert case.state == "IN_REVIEW"
    assert case.assigned_to == "ana"
    assert "FACE_GREY_BAND" in case.reasons

    resolution = review.resolve(
        ResolveCaseCommand(
            tenant_id=tenant.value,
            case_id=case.case_id,
            reviewer="ana",
            outcome="APPROVED",
            principal=TEST_PRINCIPAL,
        )
    )
    assert resolution.outcome == "APPROVED"
    assert resolution.session_state == str(SessionState.RETAINED)
    assert review.queue_depth(tenant.value)["RESOLVED"] == 1


def test_reviewer_cannot_emit_signals_only(container: Container, tenant: TenantId) -> None:
    review = HandleManualReview(container)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:resolve"])
    with pytest.raises(ValidationError):
        review.resolve(
            ResolveCaseCommand(
                tenant_id=tenant.value,
                case_id="x",
                reviewer="ana",
                outcome="SIGNALS_ONLY",
                principal=TEST_PRINCIPAL,
            )
        )


def test_empty_queue_returns_none(container: Container, tenant: TenantId) -> None:
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read"])
    case = HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is None


# --------------------------------------------------------------------------
# Purga
# --------------------------------------------------------------------------


def test_purge_removes_expired_sessions_and_keeps_the_audit_trail(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from dataclasses import replace
    from datetime import timedelta

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    expired = replace(
        session.transition_to(SessionState.EXPIRED),
        created_at=session.created_at - timedelta(days=30),
    )
    container.sessions.save(expired)

    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL)
    )
    assert session_id in result.sessions_purged
    assert result.objects_deleted >= 1
    # Queda la marca de purga, no la sesión.
    marker = container.sessions.find(tenant, SessionId(session_id))
    assert marker is not None and marker.state is SessionState.PURGED
    # La constancia de que la sesión existió y fue purgada sobrevive.
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert any(str(event.event_type) == "PURGE_COMPLETED" for event in trail)
    verify_chain(trail)


def _expired_session(container: Container, tenant: TenantId, **start: Any) -> str:
    from datetime import timedelta

    session_id = _start(container, **start).session_id
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(
        dataclasses.replace(
            session.transition_to(SessionState.EXPIRED),
            created_at=session.created_at - timedelta(days=30),
        )
    )
    return session_id


def test_purge_leaves_a_marker_without_personal_data(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _expired_session(container, tenant, external_ref="ref-externa-1")
    before = container.sessions.get(tenant, SessionId(session_id))
    PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL)
    )
    marker = container.sessions.get(tenant, SessionId(session_id))
    assert marker.subject.value == "purged" and marker.external_ref is None
    assert (marker.steps, marker.artifacts, marker.evidences) == ((), (), ())
    assert set(marker.attributes) == {"purged_at"}
    assert marker.state is SessionState.PURGED
    assert marker.created_at == before.created_at and marker.tenant_id == before.tenant_id
    assert container.sessions.find_by_external_ref(tenant, "ref-externa-1") is None
    listed = container.sessions.list_by_state(tenant, SessionState.PURGED)
    assert [s.session_id.value for s in listed] == [session_id]
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    kinds = [str(e.event_type) for e in trail]
    assert kinds.index("PURGE_REQUESTED") < kinds.index("PURGE_COMPLETED")
    verify_chain(trail)


def test_a_second_purge_is_a_no_op_and_keeps_the_chain_valid(
    container: Container, tenant: TenantId
) -> None:
    session_id = _expired_session(container, tenant)
    command = PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, session_id=session_id)
    PurgeTenantData(container).execute(command)
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    again = PurgeTenantData(container).execute(command)
    assert again.sessions_purged == () and again.skipped_purged == (session_id,)
    assert container.sessions.audit_trail(tenant, SessionId(session_id)) == trail
    verify_chain(trail)


def test_two_purges_racing_on_one_session_close_it_once(
    container: Container, tenant: TenantId
) -> None:
    session_id = _expired_session(container, tenant)
    real = container.sessions
    command = PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, session_id=session_id)

    class _OtherPurgeFirst:
        fired = False

        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            if not self.fired:
                self.fired = True
                object.__setattr__(container, "sessions", real)
                try:
                    # Sin pasar por el mutex: el de la purga exterior sigue tomado.
                    PurgeTenantData(container)._run(tenant, command)
                finally:
                    object.__setattr__(container, "sessions", self)
            return real.save_with_audit(session, events, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    hook = _OtherPurgeFirst()
    object.__setattr__(container, "sessions", hook)
    try:
        result = PurgeTenantData(container).execute(command)
    finally:
        object.__setattr__(container, "sessions", real)
    assert hook.fired
    assert result.sessions_purged == () and result.skipped_purged == (session_id,)
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert [str(e.event_type) for e in trail].count("PURGE_COMPLETED") == 1
    verify_chain(trail)


def test_a_session_changed_during_the_sweep_is_reported_and_the_rest_continue(
    container: Container, tenant: TenantId
) -> None:
    first = _expired_session(container, tenant)
    second = _expired_session(container, tenant)
    real = container.sessions

    class _ChangesFirst:
        fired = False

        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            if not self.fired:
                self.fired = True
                other = real.get(tenant, session.session_id)
                real.save(dataclasses.replace(other, version=other.version + 1))
            return real.save_with_audit(session, events, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    suspend(container, tenant)
    requested_long_ago(container, tenant)
    hook = _ChangesFirst()
    object.__setattr__(container, "sessions", hook)
    try:
        result = PurgeTenantData(container).execute(
            PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, shred_tenant_key=True)
        )
    finally:
        object.__setattr__(container, "sessions", real)
    assert hook.fired
    assert len(result.failed) == 1 and len(result.sessions_purged) == 1
    assert set(result.failed) | set(result.sessions_purged) == {first, second}
    assert result.as_dict()["failed"] == list(result.failed)
    # Con una sesión sin purgar, la clave del inquilino no se destruye.
    assert result.key_shredded is False
    for sid in result.sessions_purged:
        assert real.get(tenant, SessionId(sid)).state is SessionState.PURGED
    verify_chain(real.audit_trail(tenant, SessionId(result.failed[0])))


def test_purge_skips_blocked_sessions(container: Container, tenant: TenantId, upload: Any) -> None:
    """`BLOCKED` es limitación del tratamiento (art. 18 GDPR), no borrado."""
    session_id = _start(container).session_id
    session = container.sessions.get(tenant, SessionId(session_id))
    blocked = (
        session.transition_to(SessionState.COLLECTING)
        .transition_to(SessionState.PROCESSING)
        .transition_to(SessionState.DECIDED)
        .seal()
        .block()
    )
    container.sessions.save(blocked)

    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL)
    )
    assert session_id in result.skipped_blocked
    assert session_id not in result.sessions_purged
    assert container.sessions.find(tenant, SessionId(session_id)) is not None


def test_purge_dry_run_changes_nothing(container: Container, tenant: TenantId) -> None:
    from dataclasses import replace
    from datetime import timedelta

    session_id = _start(container).session_id
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(
        replace(
            session.transition_to(SessionState.CANCELLED),
            created_at=session.created_at - timedelta(days=30),
        )
    )
    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, dry_run=True)
    )
    assert result.dry_run is True
    assert session_id in result.sessions_purged
    assert container.sessions.find(tenant, SessionId(session_id)) is not None


def test_purge_with_shredding_destroys_the_tenant_key(
    container: Container, tenant: TenantId
) -> None:
    from onboarding_generico.errors import KeyDestroyedError

    encrypted = container.cipher.encrypt_item(tenant, {"id_number": "D23145890"})
    suspend(container, tenant)
    requested_long_ago(container, tenant)
    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, shred_tenant_key=True)
    )
    assert result.key_shredded is True
    with pytest.raises(KeyDestroyedError):
        container.cipher.decrypt_item(tenant, encrypted)


def test_purge_requires_authorization(container: Container, tenant: TenantId) -> None:
    with pytest.raises(AuthorizationError):
        PurgeTenantData(container).execute(
            PurgeCommand(tenant_id=tenant.value, principal="intruso")
        )


def test_purge_is_serialized_by_a_distributed_lock(container: Container, tenant: TenantId) -> None:
    from onboarding_generico.application.purge_tenant_data import PURGE_LOCK_RESOURCE
    from onboarding_generico.errors import LockAcquisitionError

    container.locks.acquire(tenant, PURGE_LOCK_RESOURCE, ttl_seconds=60)
    with pytest.raises(LockAcquisitionError):
        PurgeTenantData(container).execute(
            PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL)
        )


# --------------------------------------------------------------------------
# Aislamiento entre tenants
# --------------------------------------------------------------------------


def test_a_session_is_not_visible_from_another_tenant(
    container: Container, tenant: TenantId
) -> None:
    from onboarding_generico.errors import SessionNotFoundError

    session_id = _start(container).session_id
    other = TenantId("globex")
    assert container.sessions.find(other, SessionId(session_id)) is None
    with pytest.raises(SessionNotFoundError):
        container.sessions.get(other, SessionId(session_id))


def test_storage_rejects_cross_tenant_reference(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.errors import TenantIsolationError

    ref, _, _ = upload(container, tenant, "sessions/x/DOC_FRONT", b"datos")
    other = TenantId("globex")
    with pytest.raises(TenantIsolationError):
        container.storage.get(other, ref)
    assert container.storage.exists(other, ref) is False


def test_liveness_evidence_records_whether_injection_was_evaluated(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    evidence = next(
        e
        for e in container.sessions.get(tenant, SessionId(session_id)).evidences
        if str(e.kind) == "LIVENESS"
    )
    assert evidence.scores["injection_reported"] == 1.0  # el adaptador en memoria la evalúa
    assert evidence.scores["injection_detected"] == 0.0


def _photo(container: Container, tenant: TenantId, session_id: str, name: str) -> Any:
    return container.storage.put(
        tenant, f"sessions/{session_id}/{name}", name.encode(), content_type="image/jpeg"
    )


def test_reference_photo_is_deleted_when_it_cannot_be_registered(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Sin artefacto no hay fecha de purga: la foto no puede quedar en el almacén."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    real = container.liveness

    class _Hook:
        def get_result(self, *args: Any, **kwargs: Any) -> Any:
            result = real.get_result(*args, **kwargs)
            _submit_back(container, tenant, upload, session_id)  # otro escritor guarda antes
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "liveness", _Hook())
    try:
        with pytest.raises(ConcurrencyError):
            SubmitSelfie(container).execute(command)
    finally:
        object.__setattr__(container, "liveness", real)
    assert not container.storage.exists(tenant, photo)


def test_a_second_liveness_after_a_closed_step_is_rejected_and_keeps_the_photo(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Cerrado el paso no hay otra prueba ni se reemplaza la foto válida (A4)."""
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    photo = _photo(container, tenant, session_id, "foto-1")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    SubmitSelfie(container).execute(
        _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    )
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)
    stored = container.sessions.get(tenant, SessionId(session_id))
    reference = stored.artifact(ArtifactSlot.LIVENESS_REFERENCE)
    assert reference is not None and reference.ref.key == photo.key
    assert container.storage.exists(tenant, photo)


def test_reference_photo_left_by_a_failed_final_save_is_replaced_and_deleted(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Si el guardado final falla el paso sigue abierto; la foto huérfana no queda sin purga."""
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    first = _start_liveness(container, tenant, session_id)
    photo_1 = _photo(container, tenant, session_id, "foto-1")
    container.liveness.script(first.provider_session_id, score=0.97, audited_image=photo_1)
    with _FailingSave(container, fail_on=4), pytest.raises(RuntimeError):
        SubmitSelfie(container).execute(
            _selfie_command(container, tenant, upload, session_id, first.provider_session_id)
        )
    second = _start_liveness(container, tenant, session_id)
    photo_2 = _photo(container, tenant, session_id, "foto-2")
    container.liveness.script(second.provider_session_id, score=0.97, audited_image=photo_2)
    SubmitSelfie(container).execute(
        _selfie_command(container, tenant, upload, session_id, second.provider_session_id)
    )
    stored = container.sessions.get(tenant, SessionId(session_id))
    reference = stored.artifact(ArtifactSlot.LIVENESS_REFERENCE)
    assert reference is not None and reference.ref.key == photo_2.key
    assert not container.storage.exists(tenant, photo_1)
    assert container.storage.exists(tenant, photo_2)


# --------------------------------------------------------------------------
# Repetición de la prueba de vida, auditoría y decisión (A1 a A7)
# --------------------------------------------------------------------------


class _FailingSave:
    """Hace fallar el n-ésimo `save` de la sesión, con la persistencia real detrás."""

    def __init__(self, container: Container, *, fail_on: int) -> None:
        self._container = container
        self._real = container.sessions
        self._fail_on = fail_on
        self.calls = 0

    def save(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if self.calls == self._fail_on:
            raise RuntimeError("fallo de guardado simulado")
        return self._real.save(*args, **kwargs)

    def save_with_audit(self, *args: Any, **kwargs: Any) -> Any:
        """El guardado final es atómico con su auditoría: cuenta igual que un `save`."""
        self.calls += 1
        if self.calls == self._fail_on:
            raise RuntimeError("fallo de guardado simulado")
        return self._real.save_with_audit(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def __enter__(self) -> _FailingSave:
        object.__setattr__(self._container, "sessions", self)
        return self

    def __exit__(self, *exc: object) -> None:
        object.__setattr__(self._container, "sessions", self._real)


def _attempt(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    *,
    score: float,
    retry_allowed: bool = False,
    injection: bool = False,
    with_photo: bool = True,
) -> Any:
    started = _start_liveness(container, tenant, session_id)
    photo = _photo(container, tenant, session_id, "foto") if with_photo else None
    container.liveness.script(
        started.provider_session_id,
        score=score,
        injection_detected=injection,
        audited_image=photo,
        retry_allowed=retry_allowed,
    )
    return SubmitSelfie(container).execute(
        _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    )


def _events(container: Container, tenant: TenantId, session_id: str, kind: str) -> list[Any]:
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    return [e for e in trail if str(e.event_type) == kind]


def _resolve(container: Container, tenant: TenantId, session_id: str) -> Any:
    _to_processing(container, tenant, session_id)
    return ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )


def test_an_expired_attempt_leaves_no_evidence_and_can_be_repeated(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    voided = _attempt(
        container, tenant, upload, session_id, score=0.0, retry_allowed=True, with_photo=False
    )
    assert voided.liveness_retry_allowed is True and voided.liveness_passed is False
    assert voided.steps == {} and voided.evidence_ids == ()
    assert voided.as_dict()["liveness"]["retry_allowed"] is True
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert [e for e in stored.evidences if str(e.kind) == "LIVENESS"] == []
    assert len(_events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID")) == 1

    passed = _attempt(container, tenant, upload, session_id, score=0.97)
    assert passed.liveness_passed is True and passed.liveness_retry_allowed is False
    stored = container.sessions.get(tenant, SessionId(session_id))
    verdicts = {str(e.kind): str(e.verdict) for e in stored.evidences}
    assert verdicts["LIVENESS"] == "PASS" and verdicts["FACE_MATCH"] == "PASS"
    assert stored.step("liveness_check").state is StepState.SUCCEEDED


def test_an_expired_and_abandoned_liveness_is_never_approved(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    # Prueba de vida abandonada: usada y sin liberar, la persona no puede terminarla.
    started = _start_liveness(container, tenant, session_id)
    current = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(
        current.consume_liveness_session(
            started.provider_session_id, now=utc_now() - timedelta(seconds=121)
        ),
        expected_version=current.version,
    )
    result = _resolve(container, tenant, session_id)
    assert "MISSING_REQUIRED_EVIDENCE" in {r["code"] for r in result.reasons}
    assert result.state == str(SessionState.PENDING_REVIEW)
    assert result.review_case_id is not None


@pytest.mark.parametrize(
    ("age_seconds", "blocked"), [(0, True), (110, True), (121, False), (None, False)]
)
def test_a_decision_waits_while_the_liveness_is_being_evaluated(
    container: Container,
    tenant: TenantId,
    upload: Any,
    age_seconds: int | None,
    blocked: bool,
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    current = container.sessions.get(tenant, SessionId(session_id))
    moment = utc_now() - timedelta(seconds=age_seconds or 0)
    consumed = current.consume_liveness_session(started.provider_session_id, now=moment)
    if age_seconds is None:  # atadura guardada antes de que existiera `consumed_at`
        binding = dict(consumed.attributes["liveness"])
        del binding["consumed_at"]
        consumed = dataclasses.replace(consumed, attributes={"liveness": binding})
    container.sessions.save(consumed, expected_version=current.version)
    if blocked:
        with pytest.raises(DomainError) as caught:
            _resolve(container, tenant, session_id)
        assert caught.value.http_status == 409
    else:
        assert _resolve(container, tenant, session_id).state == str(SessionState.PENDING_REVIEW)


def test_a_decision_asked_in_the_middle_of_the_evaluation_is_a_409(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    real = container.liveness.get_result
    caught: list[DomainError] = []

    def _decide_meanwhile(*args: Any, **kwargs: Any) -> Any:
        try:
            ResolveDecision(container).execute(
                ResolveDecisionCommand(
                    tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
                )
            )
        except DomainError as exc:
            caught.append(exc)
        return real(*args, **kwargs)

    monkeypatch.setattr(container.liveness, "get_result", _decide_meanwhile)
    _submit_selfie(container, tenant, upload, session_id)
    assert len(caught) == 1 and caught[0].http_status == 409
    assert _resolve(container, tenant, session_id).state != str(SessionState.PENDING_REVIEW)


def test_a_voided_attempt_that_can_still_be_repeated_blocks_the_decision(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Una prueba sin evaluar queda liberada: la persona puede terminar, así que no se decide."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _attempt(container, tenant, upload, session_id, score=0.0, retry_allowed=True, with_photo=False)
    with pytest.raises(DomainError) as caught:
        _resolve(container, tenant, session_id)
    assert "liveness_check" in caught.value.details["open_steps"]


def test_a_detected_injection_stays_terminal_even_if_the_adapter_allows_a_retry(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from dataclasses import replace

    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    real = container.liveness

    class _Lenient:
        def get_result(self, *args: Any, **kwargs: Any) -> Any:
            return replace(real.get_result(*args, **kwargs), retry_allowed=True)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "liveness", _Lenient())
    try:
        result = _attempt(
            container, tenant, upload, session_id, score=0.99, injection=True, with_photo=False
        )
    finally:
        object.__setattr__(container, "liveness", real)
    assert result.liveness_retry_allowed is False and result.injection_detected is True
    assert result.steps["liveness_check"] == str(StepState.NEGATIVE)
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)


def test_a_low_score_is_a_real_rejection_and_cannot_be_repeated(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _attempt(container, tenant, upload, session_id, score=0.50, with_photo=False)
    assert result.liveness_retry_allowed is False
    assert result.steps["liveness_check"] == str(StepState.NEGATIVE)
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)


def test_selfie_is_rejected_when_the_liveness_step_is_already_closed(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    started = _start_liveness(container, tenant, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    closed = tuple(
        dataclasses.replace(step, state=StepState.NEGATIVE)
        if step.step_id == "liveness_check"
        else step
        for step in session.steps
    )
    container.sessions.save(dataclasses.replace(session, steps=closed))
    with pytest.raises(DomainError):
        SubmitSelfie(container).execute(
            _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
        )


def test_a_failed_final_save_leaves_no_step_events(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    before = len(container.sessions.audit_trail(tenant, SessionId(session_id)))
    started = _start_liveness(container, tenant, session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    with _FailingSave(container, fail_on=4), pytest.raises(RuntimeError):
        SubmitSelfie(container).execute(command)
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    # La creación y el uso de la prueba de vida sí se guardaron antes; los pasos, no.
    # El fallo técnico libera la prueba y la anula en la auditoría, con su motivo.
    assert [str(e.event_type) for e in trail[before:]] == [
        "LIVENESS_SESSION_CREATED",
        "LIVENESS_SESSION_CONSUMED",
        "LIVENESS_ATTEMPT_VOID",
    ]
    assert trail[-1].attributes["reason"] == "technical_failure"
    verify_chain(trail)


def test_a_provider_failure_leaves_the_used_attempt_audited(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)

    def _down(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(container.liveness, "get_result", _down)
    with pytest.raises(RuntimeError):
        SubmitSelfie(container).execute(
            _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
        )
    assert len(_events(container, tenant, session_id, "LIVENESS_SESSION_CONSUMED")) == 1
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))
    # El intento quedó usado, pero la persona puede crear otra prueba de vida.
    again = _start_liveness(container, tenant, session_id)
    assert again.provider_session_id != started.provider_session_id


def test_liveness_creation_and_use_are_audited_without_the_id(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    container.liveness.script(started.provider_session_id, score=0.97)
    SubmitSelfie(container).execute(
        _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    )
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    kinds = [str(e.event_type) for e in trail]
    assert kinds.index("LIVENESS_SESSION_CREATED") < kinds.index("LIVENESS_SESSION_CONSUMED")
    assert kinds.index("LIVENESS_SESSION_CONSUMED") < kinds.index(
        "STEP_COMPLETED", kinds.index("LIVENESS_SESSION_CONSUMED")
    )
    created = _events(container, tenant, session_id, "LIVENESS_SESSION_CREATED")[0]
    consumed = _events(container, tenant, session_id, "LIVENESS_SESSION_CONSUMED")[0]
    assert created.attributes["attempt"] == consumed.attributes["attempt"]
    assert len(created.attributes["attempt"]) == 16
    for event in trail:
        assert started.provider_session_id not in repr(event.attributes)
        assert started.client_token not in repr(event.attributes)
    verify_chain(trail)


def test_decision_with_a_concurrent_writer_raises_a_concurrency_error(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)
    real = container.sessions

    class _Racing:
        def audit_trail(self, *args: Any, **kwargs: Any) -> Any:
            other = real.get(tenant, SessionId(session_id))
            real.save(dataclasses.replace(other, version=other.version + 1))
            return real.audit_trail(*args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _Racing())
    try:
        with pytest.raises(ConcurrencyError):
            ResolveDecision(container).execute(
                ResolveDecisionCommand(
                    tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
                )
            )
    finally:
        object.__setattr__(container, "sessions", real)
    assert _events(container, tenant, session_id, "DECISION_ISSUED") == []


def test_the_global_liveness_threshold_is_the_floor_for_a_lenient_tenant(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {"jurisdiction": "MX", "thresholds": {"liveness_min": 0.80}}
    )
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _attempt(container, tenant, upload, session_id, score=0.85, with_photo=False)
    assert result.liveness_passed is False
    decision = _resolve(container, tenant, session_id)
    failed = [r for r in decision.reasons if r["code"] == "PAD_FAILED"]
    assert failed and failed[0]["threshold"] == pytest.approx(0.90)


def test_a_flow_without_liveness_is_never_approved_on_its_own(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    without = tuple(s for s in session.steps if s.step_id != "liveness_check")
    without = tuple(
        dataclasses.replace(
            s,
            depends_on=tuple(d for d in s.depends_on if d != "liveness_check"),
            # Los pasos que quedaban abiertos se cierran: decidir exige que no haya ninguno.
            state=s.state if s.is_terminal else StepState.SKIPPED,
        )
        for s in without
    )
    container.sessions.save(dataclasses.replace(session, steps=without))
    result = _resolve(container, tenant, session_id)
    assert "MISSING_REQUIRED_EVIDENCE" in {r["code"] for r in result.reasons}
    assert result.state == str(SessionState.PENDING_REVIEW)


# --------------------------------------------------------------------------
# Llamadas simultáneas: ni se repite un rechazo ni se rompe la auditoría
# --------------------------------------------------------------------------


def _evaluate_while(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    meanwhile: Any,
    *,
    score: float,
    retry_allowed: bool = False,
    similarity: float | None = None,
) -> Any:
    """Envía una selfie y ejecuta `meanwhile` justo después de que responde el proveedor."""
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(
        started.provider_session_id, score=score, audited_image=photo, retry_allowed=retry_allowed
    )
    if similarity is not None:
        container.face_match.default_similarity = similarity  # type: ignore[attr-defined]
    real_liveness, real_compare = container.liveness, container.face_match

    class _Liveness:
        def get_result(self, *args: Any, **kwargs: Any) -> Any:
            result = real_liveness.get_result(*args, **kwargs)
            if similarity is None:
                meanwhile()
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(real_liveness, name)

    class _FaceMatch:
        def compare(self, *args: Any, **kwargs: Any) -> Any:
            result = real_compare.compare(*args, **kwargs)
            if similarity is not None:
                meanwhile()
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(real_compare, name)

    object.__setattr__(container, "liveness", _Liveness())
    object.__setattr__(container, "face_match", _FaceMatch())
    try:
        return SubmitSelfie(container).execute(command)
    finally:
        object.__setattr__(container, "liveness", real_liveness)
        object.__setattr__(container, "face_match", real_compare)


def test_a_rejection_cannot_be_dodged_by_creating_another_liveness_meanwhile(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)

    def _another() -> None:
        with pytest.raises(DomainError):
            _start_liveness(container, tenant, session_id)

    result = _evaluate_while(container, tenant, upload, session_id, _another, score=0.50)
    assert result.liveness_passed is False
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.step("liveness_check").state is StepState.NEGATIVE
    assert "PAD_FAILED" in {r["code"] for r in _resolve(container, tenant, session_id).reasons}


@pytest.mark.parametrize(
    ("score", "similarity"), [(0.50, None), (0.97, 0.10)], ids=["liveness", "rostro"]
)
def test_a_rejection_that_could_not_be_saved_still_blocks_the_retry(
    container: Container, tenant: TenantId, upload: Any, score: float, similarity: float | None
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)

    def _document() -> None:  # escritura concurrente
        _submit_back(container, tenant, upload, session_id)

    with pytest.raises(ConcurrencyError):
        _evaluate_while(
            container, tenant, upload, session_id, _document, score=score, similarity=similarity
        )
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)
    # Recién consumida, todavía se la considera en evaluación.
    with pytest.raises(DomainError, match="se está evaluando"):
        _resolve_now(container, tenant, session_id)
    _age_consumption(container, tenant, session_id)
    # La persona ya no puede terminar (la atadura quedó usada): la decisión va a revisión.
    result = _resolve(container, tenant, session_id)
    assert result.state == str(SessionState.PENDING_REVIEW)
    assert result.review_case_id is not None
    assert "MISSING_REQUIRED_EVIDENCE" in {r["code"] for r in result.reasons}
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


def test_a_void_attempt_with_a_concurrent_document_keeps_the_chain_valid(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)

    def _document() -> None:
        _submit_back(container, tenant, upload, session_id)

    voided = _evaluate_while(
        container, tenant, upload, session_id, _document, score=0.0, retry_allowed=True
    )
    assert voided.liveness_retry_allowed is True
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))
    assert _attempt(container, tenant, upload, session_id, score=0.97).liveness_passed is True


def test_a_decision_right_after_the_atomic_save_keeps_the_chain_valid(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    real = container.sessions

    class _Interleaved:
        fired = False

        def _fire(self, session: Any) -> None:
            if not self.fired and len(session.evidences) >= 3:
                self.fired = True
                object.__setattr__(container, "sessions", real)
                try:
                    _resolve(container, tenant, session_id)
                finally:
                    object.__setattr__(container, "sessions", self)

        def save(self, session: Any, **kwargs: Any) -> Any:
            saved = real.save(session, **kwargs)
            self._fire(session)
            return saved

        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            saved = real.save_with_audit(session, events, **kwargs)
            self._fire(session)
            return saved

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    hook = _Interleaved()
    object.__setattr__(container, "sessions", hook)
    try:
        _submit_back(container, tenant, upload, session_id)
    finally:
        object.__setattr__(container, "sessions", real)
    assert hook.fired
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


def test_a_selfie_sent_before_the_document_is_rejected_without_consuming_the_id(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Sin el documento la prueba de vida no puede correr: 409 y el id sigue siendo utilizable."""
    session_id = _start(container).session_id
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    spy = _SpyFaceMatch(container.face_match)
    object.__setattr__(container, "face_match", spy)
    with pytest.raises(DomainError, match="el documento debe procesarse antes"):
        SubmitSelfie(container).execute(command)
    assert spy.calls == 0
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is False
    assert _events(container, tenant, session_id, "STEP_COMPLETED") == []
    assert _events(container, tenant, session_id, "LIVENESS_SESSION_CONSUMED") == []

    # Con el documento procesado, el mismo id sirve y la sesión se puede decidir.
    _submit_document(container, tenant, upload, session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    assert SubmitSelfie(container).execute(command).matched is True
    # El inquilino de prueba solo emite señales: aprobar es cerrar sin revisión.
    result = _resolve(container, tenant, session_id)
    assert result.state == str(SessionState.RETAINED)
    assert not {"MISSING_REQUIRED_EVIDENCE", "PAD_FAILED"} & {r["code"] for r in result.reasons}


def test_a_decision_with_open_required_steps_is_rejected(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    command = ResolveDecisionCommand(
        tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
    )
    # Recién creada (CREATED): todos los pasos están abiertos.
    with pytest.raises(DomainError, match="pasos requeridos sin cerrar") as created:
        ResolveDecision(container).execute(command)
    assert "liveness_check" in created.value.details["open_steps"]
    # Con el documento procesado, aún falta la biometría.
    _submit_document(container, tenant, upload, session_id)
    _to_processing(container, tenant, session_id)
    with pytest.raises(DomainError) as partial:
        ResolveDecision(container).execute(command)
    assert set(partial.value.details["open_steps"]) >= {"liveness_check"}
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.state is SessionState.PROCESSING
    assert _events(container, tenant, session_id, "DECISION_ISSUED") == []


def test_a_rejected_liveness_skips_the_face_match_and_the_session_can_be_decided(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _attempt(container, tenant, upload, session_id, score=0.50)
    assert result.liveness_passed is False
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.step("biometric_matching").state is StepState.SKIPPED
    decision = _resolve(container, tenant, session_id)
    assert "PAD_FAILED" in {r["code"] for r in decision.reasons}
    assert decision.state in {str(SessionState.RETAINED), str(SessionState.PENDING_REVIEW)}


def _fail_the_provider(container: Container, monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(container.liveness, "get_result", _down)


def test_a_technical_failure_voids_the_attempt_with_its_reason(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    _fail_the_provider(container, monkeypatch)
    with pytest.raises(RuntimeError, match="proveedor caído"):
        SubmitSelfie(container).execute(
            _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
        )
    voids = _events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID")
    consumed = _events(container, tenant, session_id, "LIVENESS_SESSION_CONSUMED")
    assert len(voids) == 1
    assert dict(voids[0].attributes) == {
        "attempt": consumed[0].attributes["attempt"],
        "reason": "technical_failure",
    }
    assert started.provider_session_id not in repr(voids[0].attributes)
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


def test_a_technical_failure_reports_the_original_error_even_if_the_audit_fails_too(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    _fail_the_provider(container, monkeypatch)
    real = container.sessions

    class _AuditDown:
        def append_audit_event(self, event: Any) -> Any:
            if str(event.event_type) == "LIVENESS_ATTEMPT_VOID":
                raise OSError("auditoría caída")
            return real.append_audit_event(event)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _AuditDown())
    try:
        with pytest.raises(RuntimeError, match="proveedor caído"):
            SubmitSelfie(container).execute(command)
    finally:
        object.__setattr__(container, "sessions", real)
    assert _events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID") == []
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


def test_a_real_rejection_leaves_no_void_event(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _attempt(container, tenant, upload, session_id, score=0.50)
    assert _events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID") == []


def test_an_unevaluated_attempt_is_voided_with_its_reason(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _attempt(container, tenant, upload, session_id, score=0.0, retry_allowed=True, with_photo=False)
    void = _events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID")[0]
    assert void.attributes["reason"] == "not_evaluated"


def _scripted_document(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    *,
    data: bytes = b"imagen-frontal",
    **ocr: Any,
) -> None:
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, data)
    container.ocr.script(ref, _with_field_lines(TD1_CANONICAL, CLAIMS), **ocr)
    container.mrz.script(ref, TD1_CANONICAL)
    container.llm.script("MX/INE_2019", dict(CLAIMS))
    SubmitDocument(container).execute(
        SubmitDocumentCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            slot="DOC_FRONT",
            object_key=key,
            sha256=digest,
            size_bytes=size,
            principal=TEST_PRINCIPAL,
        )
    )


def test_a_doubtful_document_reading_goes_to_review_instead_of_a_dead_end(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _scripted_document(container, tenant, upload, session_id, confidence=0.30)
    _submit_selfie(container, tenant, upload, session_id)
    result = _resolve(container, tenant, session_id)
    assert result.state == str(SessionState.PENDING_REVIEW)
    assert result.review_case_id is not None
    codes = {r["code"] for r in result.reasons}
    assert {"MISSING_REQUIRED_EVIDENCE", "OCR_LOW_CONFIDENCE"} <= codes


def _age_consumption(container: Container, tenant: TenantId, session_id: str) -> None:
    """Retrasa `consumed_at` más allá del margen de evaluación."""
    session = container.sessions.get(tenant, SessionId(session_id))
    binding = {
        **session.attributes["liveness"],
        "consumed_at": (utc_now() - timedelta(seconds=121)).isoformat(),
    }
    container.sessions.save(
        dataclasses.replace(session, attributes={**session.attributes, "liveness": binding})
    )


def _set_steps(
    container: Container, tenant: TenantId, session_id: str, state: StepState, *step_ids: str
) -> None:
    """Deja los pasos indicados en ese estado, como tras un fallo del proveedor."""
    session = container.sessions.get(tenant, SessionId(session_id))
    steps = tuple(
        dataclasses.replace(s, state=state) if s.step_id in step_ids else s for s in session.steps
    )
    container.sessions.save(dataclasses.replace(session, steps=steps))


def test_a_document_failed_by_the_provider_goes_to_review(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onboarding_generico.errors import ProviderError

    session_id = _start(container).session_id

    def _down(*_args: Any, **_kwargs: Any) -> Any:
        raise ProviderError("proveedor de OCR caído")

    monkeypatch.setattr(container.ocr, "detect_text", _down)
    with pytest.raises(ProviderError):
        _submit_document(container, tenant, upload, session_id)
    _set_steps(container, tenant, session_id, StepState.SUCCEEDED, "document_alignment")
    _set_steps(container, tenant, session_id, StepState.FAILED, "data_extraction_ocr")
    _submit_selfie(container, tenant, upload, session_id)
    result = _resolve(container, tenant, session_id)
    assert result.state == str(SessionState.PENDING_REVIEW)
    assert result.review_case_id is not None


def test_a_healthy_session_with_the_selfie_pending_still_answers_409(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    with pytest.raises(DomainError) as caught:
        _resolve(container, tenant, session_id)
    assert "liveness_check" in caught.value.details["open_steps"]


def test_a_selfie_when_the_liveness_step_is_unreachable_says_so_without_consuming(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    session = container.sessions.get(tenant, SessionId(session_id))
    # Con el paso previo de la prueba de vida fallido, esta no podrá correr nunca.
    reopened = tuple(
        dataclasses.replace(s, state=StepState.PENDING) if s.step_id == "liveness_check" else s
        for s in session.steps
    )
    container.sessions.save(dataclasses.replace(session, steps=reopened))
    _set_steps(container, tenant, session_id, StepState.FAILED, "document_alignment")
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    with pytest.raises(DomainError, match="ya no puede realizarse"):
        SubmitSelfie(container).execute(command)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is False


class _CommitAuditDown:
    """Hace fallar la escritura atómica de sesión y auditoría cuando lleva eventos de pasos."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
        if any(str(e.event_type) == "STEP_COMPLETED" for e in events):
            raise OSError("auditoría caída")
        return self._real.save_with_audit(session, events, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_a_failed_audit_at_the_final_commit_leaves_the_session_unsaved_and_frees_the_attempt(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Sesión y auditoría son un solo acto: sin auditoría no hay resultado guardado."""
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    real = container.sessions
    object.__setattr__(container, "sessions", _CommitAuditDown(real))
    try:
        with pytest.raises(OSError, match="auditoría caída"):
            SubmitSelfie(container).execute(command)
    finally:
        object.__setattr__(container, "sessions", real)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.step("liveness_check").state is not StepState.SUCCEEDED
    # Nada se guardó y no hubo rechazo: la persona puede repetir la prueba.
    assert stored.attributes["liveness"].get("released") is True
    assert len(_events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID")) == 1
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


def test_a_rejection_whose_audit_fails_stays_consumed_and_cannot_be_repeated(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    container.liveness.script(started.provider_session_id, score=0.10)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    real = container.sessions
    object.__setattr__(container, "sessions", _CommitAuditDown(real))
    try:
        with pytest.raises(OSError, match="auditoría caída"):
            SubmitSelfie(container).execute(command)
    finally:
        object.__setattr__(container, "sessions", real)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is True
    assert stored.attributes["liveness"].get("released") is not True
    assert _events(container, tenant, session_id, "LIVENESS_ATTEMPT_VOID") == []
    with pytest.raises(ValidationError):
        SubmitSelfie(container).execute(command)
    # Tampoco se puede abrir otra prueba de vida: el rechazo no se evade.
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)


# --------------------------------------------------------------------------
# Propiedad: ningún desenlace del documento deja la sesión sin salida
# --------------------------------------------------------------------------


def _document_scenario(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    scenario: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Procesa el documento con el desenlace indicado (los fallos se propagan al llamador)."""
    from onboarding_generico.errors import ProviderError
    from onboarding_generico.ports.imaging import AlignmentResult

    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"imagen-frontal")
    container.ocr.script(ref, TD1_CANONICAL, confidence=0.30 if scenario == "low_ocr" else 0.97)
    container.llm.script("MX/INE_2019", dict(CLAIMS))
    if scenario != "no_mrz":
        mrz = TD1_CANONICAL
        if scenario == "invalid_mrz":
            mrz = TD1_CANONICAL.replace("D231458907", "D231458906", 1)
        container.mrz.script(ref, mrz)
    if scenario == "recapture":
        container.alignment.script(
            ref,
            AlignmentResult(
                aligned=ref, detected=True, sharpness=0.1, glare=0.8, resolution_px=300
            ),
        )
    if scenario == "inconsistent":
        container.llm.script("MX/INE_2019", {**CLAIMS, "last_name": "OTRO"})

    def _down(*_args: Any, **_kwargs: Any) -> Any:
        raise ProviderError("proveedor caído")

    for stage, target, method in (
        ("fail_alignment", container.alignment, "align"),
        ("fail_ocr", container.ocr, "detect_text"),
        ("fail_llm", container.llm, "extract_structured"),
    ):
        if scenario == stage:
            monkeypatch.setattr(target, method, _down)
    SubmitDocument(container).execute(
        SubmitDocumentCommand(
            tenant_id=tenant.value,
            session_id=session_id,
            slot="DOC_FRONT",
            object_key=key,
            sha256=digest,
            size_bytes=size,
            principal=TEST_PRINCIPAL,
        )
    )


def _resolve_now(container: Container, tenant: TenantId, session_id: str) -> Any:
    """Decide sin mover antes la sesión a PROCESSING (no altera el estado si responde 409)."""
    return ResolveDecision(container).execute(
        ResolveDecisionCommand(
            tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
        )
    )


#: Desenlaces tras los que la persona no puede terminar el paso: se decide o va a revisión.
_DEAD_END_SCENARIOS = ["valid", "no_mrz", "invalid_mrz", "inconsistent", "low_ocr"]
#: Desenlaces que no se guardan o piden otra captura: la persona puede reenviar el documento.
_RETRYABLE_SCENARIOS = ["recapture", "fail_alignment", "fail_ocr", "fail_llm"]


@pytest.mark.parametrize("scenario", _DEAD_END_SCENARIOS)
def test_no_document_outcome_leaves_the_session_undecidable(
    container: Container,
    tenant: TenantId,
    upload: Any,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    session_id = _start(container).session_id
    _document_scenario(container, tenant, upload, session_id, scenario, monkeypatch)
    # Con la selfie todavía pendiente y alcanzable, la persona puede terminar: 409.
    with pytest.raises(DomainError, match="pasos requeridos sin cerrar"):
        _resolve_now(container, tenant, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    result = _resolve(container, tenant, session_id)
    assert result.state in {str(SessionState.RETAINED), str(SessionState.PENDING_REVIEW)}
    if scenario != "valid":
        # Nunca más permisivo que antes: lo que falta o dudoso se revisa o consta como señal.
        assert result.reasons, scenario


@pytest.mark.parametrize("scenario", _RETRYABLE_SCENARIOS)
def test_a_retryable_document_outcome_blocks_the_decision_until_the_retry(
    container: Container,
    tenant: TenantId,
    upload: Any,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    from onboarding_generico.errors import ProviderError

    session_id = _start(container).session_id
    with contextlib.suppress(ProviderError):
        _document_scenario(container, tenant, upload, session_id, scenario, monkeypatch)
    with pytest.raises(DomainError, match="pasos requeridos sin cerrar"):
        _resolve_now(container, tenant, session_id)
    # El proveedor se recupera o la persona recaptura: reenviar cierra todo.
    monkeypatch.undo()
    if scenario == "recapture":
        from onboarding_generico.ports.imaging import AlignmentResult

        ref, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_FRONT", b"imagen-frontal")
        container.alignment.script(
            ref,
            AlignmentResult(
                aligned=ref, detected=True, sharpness=0.9, glare=0.1, resolution_px=2000
            ),
        )
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    result = _resolve(container, tenant, session_id)
    assert result.state in {str(SessionState.RETAINED), str(SessionState.PENDING_REVIEW)}


def test_a_document_without_mrz_closes_cross_field_as_skipped(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _start(container).session_id
    _document_scenario(container, tenant, upload, session_id, "no_mrz", monkeypatch)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.step("mrz_parse").state is StepState.SKIPPED
    assert stored.step("cross_field_validation").state is StepState.SKIPPED


def test_a_purge_during_a_document_leaves_no_claims_behind(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    command = PurgeCommand(tenant_id=tenant.value, principal=TEST_PRINCIPAL, session_id=session_id)
    real = container.cipher

    class _PurgedMidway:
        fired = False

        def encrypt_item(self, *args: Any, **kwargs: Any) -> Any:
            if not self.fired:
                self.fired = True
                current = container.sessions.get(tenant, SessionId(session_id))
                container.sessions.save(current.transition_to(SessionState.EXPIRED))
                PurgeTenantData(container).execute(command)
            return real.encrypt_item(*args, **kwargs)

    object.__setattr__(container, "cipher", _PurgedMidway())
    try:
        with pytest.raises(ConcurrencyError):
            _submit_document(container, tenant, upload, session_id)
    finally:
        object.__setattr__(container, "cipher", real)
    # La carrera ocurrió y no quedó nada, sin necesidad de repetir la purga.
    assert container.sessions.get(tenant, SessionId(session_id)).state is SessionState.PURGED
    assert container.idempotency.result_for(tenant, "claims", session_id) == {"encrypted": None}

    again = PurgeTenantData(container).execute(command)
    assert again.skipped_purged == (session_id,)
    assert container.idempotency.result_for(tenant, "claims", session_id) == {"encrypted": None}


# --------------------------------------------------------------------------
# La comparación que decide es la foto verificada contra el anverso del documento
# --------------------------------------------------------------------------


class _FaceByContent:
    """Doble local: el rostro es lo que precede a `:` en los bytes de cada imagen.

    El doble en memoria no distingue imágenes (un par sin guion siempre coincide).
    """

    def __init__(self, container: Container) -> None:
        self._container = container
        self._inner = container.face_match
        self.compared: list[tuple[str, str]] = []

    def compare(
        self, tenant_id: TenantId, reference: Any, candidate: Any, *, threshold: float = 0.82
    ) -> Any:
        faces = [
            self._container.storage.get(tenant_id, ref).split(b":")[0]
            for ref in (reference, candidate)
        ]
        self.compared.append((reference.key.rsplit("/", 1)[-1], candidate.key.rsplit("/", 1)[-1]))
        self._inner.script(reference, candidate, 0.95 if faces[0] == faces[1] else 0.10)
        return self._inner.compare(tenant_id, reference, candidate, threshold=threshold)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _submit_faces(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    *,
    live: bytes,
    selfie: bytes,
) -> tuple[Any, _FaceByContent]:
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    _, digest, size = upload(container, tenant, command.object_key, selfie)
    photo = upload(container, tenant, f"sessions/{session_id}/foto", live)[0]
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    faces = _FaceByContent(container)
    object.__setattr__(container, "face_match", faces)
    command = dataclasses.replace(command, sha256=digest, size_bytes=size)
    return SubmitSelfie(container).execute(command), faces


def _document_of(
    container: Container, tenant: TenantId, upload: Any, session_id: str, face: bytes
) -> None:
    _scripted_document(container, tenant, upload, session_id, data=face + b":documento")


def test_someone_elses_document_with_ones_own_face_does_not_match_nor_approve(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _document_of(container, tenant, upload, session_id, b"victima")
    result, faces = _submit_faces(
        container, tenant, upload, session_id, live=b"impostor:vivo", selfie=b"impostor:selfie"
    )
    assert faces.compared == [("foto", "DOC_FRONT")]
    assert result.liveness_passed is True and result.matched is False
    assert result.steps["biometric_matching"] == str(StepState.NEGATIVE)
    with pytest.raises(DomainError):
        _start_liveness(container, tenant, session_id)
    decision = _resolve(container, tenant, session_id)
    assert "FACE_NO_MATCH" in {r["code"] for r in decision.reasons}


def test_the_selfie_no_longer_changes_the_result(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _document_of(container, tenant, upload, session_id, b"titular")
    result, faces = _submit_faces(
        container, tenant, upload, session_id, live=b"titular:vivo", selfie=b"otra:selfie"
    )
    assert result.matched is True and faces.compared == [("foto", "DOC_FRONT")]
    stored = container.sessions.get(tenant, SessionId(session_id))
    evidence = next(e for e in stored.evidences if str(e.kind) == "FACE_MATCH")
    assert evidence.scores["candidate_is_document_front"] == 1.0
    event = next(
        e
        for e in _events(container, tenant, session_id, "STEP_COMPLETED")
        if e.attributes["step_id"] == "biometric_matching"
    )
    assert event.attributes["reference_slot"] == "LIVENESS_REFERENCE"
    assert event.attributes["candidate_slot"] == "DOC_FRONT"
    assert "sessions/" not in str(dict(event.attributes))


class _WithoutDocument:
    """Repositorio que entrega la sesión sin el anverso a partir de la lectura indicada."""

    def __init__(self, inner: Any, *, from_read: int) -> None:
        self._inner = inner
        self._from_read = from_read
        self._reads = 0

    def get(self, tenant_id: TenantId, session_id: SessionId) -> Any:
        session = self._inner.get(tenant_id, session_id)
        self._reads += 1
        if self._reads < self._from_read:
            return session
        kept = {k: v for k, v in session.attributes.items() if k != "document_image"}
        return dataclasses.replace(session, attributes=kept)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@pytest.mark.parametrize("from_read", [1, 2], ids=["al-recibir", "durante-la-evaluacion"])
def test_a_session_without_the_document_image_never_matches(
    container: Container, tenant: TenantId, upload: Any, from_read: int
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    spy = _SpyFaceMatch(container.face_match)
    object.__setattr__(container, "face_match", spy)
    real = container.sessions
    object.__setattr__(container, "sessions", _WithoutDocument(real, from_read=from_read))
    try:
        if from_read == 1:
            with pytest.raises(DomainError, match="el documento debe procesarse antes"):
                SubmitSelfie(container).execute(command)
        else:
            result = SubmitSelfie(container).execute(command)
            assert result.matched is False
            assert result.steps["biometric_matching"] == str(StepState.NEGATIVE)
    finally:
        object.__setattr__(container, "sessions", real)
    assert spy.calls == 0
    stored = real.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is (from_read != 1)


def _document_command(
    tenant: TenantId, session_id: str, slot: str, key: str, digest: str, size: int
) -> SubmitDocumentCommand:
    return SubmitDocumentCommand(
        tenant_id=tenant.value,
        session_id=session_id,
        slot=slot,
        object_key=key,
        sha256=digest,
        size_bytes=size,
        principal=TEST_PRINCIPAL,
    )


def _submit_side(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    slot: str,
    key_name: str,
    data: bytes,
) -> Any:
    key = f"sessions/{session_id}/{key_name}"
    ref, digest, size = upload(container, tenant, key, data)
    container.ocr.script(ref, _with_field_lines(TD1_CANONICAL, CLAIMS))
    container.mrz.script(ref, TD1_CANONICAL)
    container.llm.script("MX/INE_2019", dict(CLAIMS))
    return SubmitDocument(container).execute(
        _document_command(tenant, session_id, slot, key, digest, size)
    )


@pytest.mark.parametrize("key_name", ["DOC_FRONT-2", "DOC_FRONT"], ids=["otra-clave", "misma"])
@pytest.mark.parametrize("compared_before", [False, True], ids=["antes", "despues-del-cotejo"])
def test_a_second_front_after_acceptance_is_rejected_and_changes_nothing(
    container: Container, tenant: TenantId, upload: Any, key_name: str, compared_before: bool
) -> None:
    session_id = _start(container).session_id
    _document_of(container, tenant, upload, session_id, b"victima")
    if compared_before:
        _submit_faces(
            container, tenant, upload, session_id, live=b"victima:vivo", selfie=b"victima:s"
        )
    before = container.sessions.get(tenant, SessionId(session_id))
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    # Con otra clave; con la misma, el objeto se sobrescribe pero el envío igual se rechaza.
    with pytest.raises(DomainError, match="ya fue aceptado") as caught:
        _submit_side(
            container, tenant, upload, session_id, "DOC_FRONT", key_name, b"impostor:documento"
        )
    assert caught.value.http_status == 409
    assert container.sessions.get(tenant, SessionId(session_id)) == before
    assert container.sessions.audit_trail(tenant, SessionId(session_id)) == trail


def test_the_comparison_uses_the_accepted_front(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _document_of(container, tenant, upload, session_id, b"victima")
    with pytest.raises(DomainError, match="ya fue aceptado"):
        _submit_side(
            container, tenant, upload, session_id, "DOC_FRONT", "DOC_FRONT-2", b"impostor:d"
        )
    result, _ = _submit_faces(
        container, tenant, upload, session_id, live=b"impostor:vivo", selfie=b"impostor:s"
    )
    assert result.matched is False


def test_an_object_overwritten_after_reading_is_never_compared(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _document_of(container, tenant, upload, session_id, b"victima")
    upload(container, tenant, f"sessions/{session_id}/DOC_FRONT", b"impostor:documento")
    result, faces = _submit_faces(
        container, tenant, upload, session_id, live=b"impostor:vivo", selfie=b"impostor:s"
    )
    assert faces.compared == [] and result.matched is False
    assert result.steps["biometric_matching"] == str(StepState.NEGATIVE)
    codes = {r["code"] for r in _resolve(container, tenant, session_id).reasons}
    assert "FACE_NO_MATCH" in codes


def test_the_back_sent_first_reads_nothing_and_is_never_the_candidate(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    back = _submit_side(
        container, tenant, upload, session_id, "DOC_BACK", "DOC_BACK", b"victima:dorso"
    )
    assert back.steps == {} and back.evidence_ids == ()
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.document_image is None and stored.evidences == ()
    assert all(step.state is StepState.PENDING for step in stored.steps)
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    with pytest.raises(DomainError, match="el documento debe procesarse antes"):
        SubmitSelfie(container).execute(command)
    _document_of(container, tenant, upload, session_id, b"titular")
    result, faces = _submit_faces(
        container, tenant, upload, session_id, live=b"titular:vivo", selfie=b"titular:s"
    )
    assert result.matched is True and faces.compared == [("foto", "DOC_FRONT")]


def test_a_recapture_before_acceptance_is_compared_against_the_accepted_image(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.ports.imaging import AlignmentResult

    session_id = _start(container).session_id
    ref, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_FRONT", b"borrosa:doc")
    container.alignment.script(
        ref,
        AlignmentResult(aligned=ref, detected=True, sharpness=0.1, glare=0.9, resolution_px=200),
    )
    first = _submit_side(
        container, tenant, upload, session_id, "DOC_FRONT", "DOC_FRONT", b"borrosa:doc"
    )
    assert first.recapture_required is True
    assert container.sessions.get(tenant, SessionId(session_id)).document_image is None
    # Sin documento aceptado la prueba de vida no se consume: la sesión conserva su salida.
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    with pytest.raises(DomainError, match="el documento debe procesarse antes"):
        SubmitSelfie(container).execute(command)
    assert first.upload_target is not None
    name = first.upload_object_key.rsplit("/", 1)[-1]
    _submit_side(container, tenant, upload, session_id, "DOC_FRONT", name, b"titular:doc")
    accepted = container.sessions.get(tenant, SessionId(session_id)).document_image
    assert accepted is not None and accepted.key.endswith(f"/{name}")
    result, faces = _submit_faces(
        container, tenant, upload, session_id, live=b"titular:vivo", selfie=b"titular:s"
    )
    assert result.matched is True and faces.compared == [("foto", name)]
    assert _resolve(container, tenant, session_id).state == str(SessionState.RETAINED)


# --------------------------------------------------------------------------
# Pisos globales del cotejo, coincidencia parcial y claves de recaptura
# --------------------------------------------------------------------------


def test_tenant_thresholds_cannot_loosen_the_face_match_floor(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    loose = {"face_match_min": 0.60, "face_match_grey_band_low": 0.50}
    container.config.register_tenant(tenant, {"thresholds": loose})
    assert container.config.get_thresholds(tenant)["face_match_min"] == 0.60
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id, similarity=0.70)
    codes = {r["code"] for r in _resolve(container, tenant, session_id).reasons}
    assert "FACE_NO_MATCH" in codes and "DEFAULT_POLICY" not in codes


@pytest.mark.parametrize("similarity", [0.99, 0.10])
def test_a_partial_match_goes_to_review(
    container: Container, tenant: TenantId, upload: Any, similarity: float
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    real = container.face_match

    class _Partial:
        def compare(self, *args: Any, **kwargs: Any) -> Any:
            return dataclasses.replace(real.compare(*args, **kwargs), partial_match=True)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "face_match", _Partial())
    result = _submit_selfie(container, tenant, upload, session_id, similarity=similarity)
    assert result.matched is False and result.grey_band is True
    assert result.steps["biometric_matching"] == str(StepState.INCONCLUSIVE)
    decision = _resolve(container, tenant, session_id)
    assert decision.state == str(SessionState.PENDING_REVIEW)
    codes = {r["code"] for r in decision.reasons}
    assert "FACE_PARTIAL_MATCH" in codes and "FACE_NO_MATCH" not in codes


def _blurry_front(
    container: Container, tenant: TenantId, upload: Any, session_id: str
) -> tuple[Any, str]:
    from onboarding_generico.ports.imaging import AlignmentResult

    ref, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_FRONT", b"borrosa")
    container.alignment.script(
        ref,
        AlignmentResult(aligned=ref, detected=True, sharpness=0.1, glare=0.9, resolution_px=200),
    )
    result = _submit_side(
        container, tenant, upload, session_id, "DOC_FRONT", "DOC_FRONT", b"borrosa"
    )
    return result, ref.key


def test_a_recapture_gets_a_new_upload_key(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    result, first_key = _blurry_front(container, tenant, upload, session_id)
    target = result.as_dict()["upload_target"]
    assert target["slot"] == "DOC_FRONT" and target["url"]
    assert target["object_key"].startswith(f"sessions/{session_id}/DOC_FRONT-")
    assert not first_key.endswith(target["object_key"])
    # Otro contenido con la clave anterior: 409 sin tocar la sesión.
    before = container.sessions.get(tenant, SessionId(session_id))
    with pytest.raises(DomainError, match="clave nueva"):
        _submit_side(container, tenant, upload, session_id, "DOC_FRONT", "DOC_FRONT", b"otra")
    assert container.sessions.get(tenant, SessionId(session_id)) == before
    # Con la clave entregada la sesión sigue.
    name = target["object_key"].rsplit("/", 1)[-1]
    accepted = _submit_side(container, tenant, upload, session_id, "DOC_FRONT", name, b"buena")
    assert accepted.recapture_required is False
    assert "upload_target" not in accepted.as_dict()
    image = container.sessions.get(tenant, SessionId(session_id)).document_image
    assert image is not None and image.key.endswith(name)


def test_an_object_changed_while_it_is_read_is_not_bound(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from onboarding_generico.errors import IntegrityError

    session_id = _start(container).session_id
    key = f"sessions/{session_id}/DOC_FRONT"
    real = container.ocr.detect_text

    def _overwrite(*args: Any, **kwargs: Any) -> Any:
        upload(container, tenant, key, b"otra-imagen")
        return real(*args, **kwargs)

    monkeypatch.setattr(container.ocr, "detect_text", _overwrite)
    with pytest.raises(IntegrityError):
        _submit_document(container, tenant, upload, session_id)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.document_image is None and stored.evidences == ()


# --------------------------------------------------------------------------
# Rostro dentro del documento (ADR-0021)
# --------------------------------------------------------------------------

_PORTRAIT = BoundingBox(0.40, 0.15, 0.15, 0.20)
_GHOST = BoundingBox(0.70, 0.30, 0.05, 0.07)
_FAR = BoundingBox(0.02, 0.75, 0.15, 0.20)


_REASON_BY_CHECK = {
    "OUTSIDE": "FACE_PORTRAIT_OUTSIDE",
    "NO_PORTRAIT": "FACE_PORTRAIT_NOT_FOUND",
    "NO_GEOMETRY": "FACE_PORTRAIT_NO_GEOMETRY",
    "IMPLAUSIBLE_SIZE": "FACE_PORTRAIT_IMPLAUSIBLE_SIZE",
    "INSIDE": "FACE_PORTRAIT_UNCONFIRMED",
}


def _selfie_on_scripted_faces(
    container: Container,
    tenant: TenantId,
    upload: Any,
    session_id: str,
    faces: Any,
    *,
    partial: bool = False,
    similarity: float = 0.93,
) -> Any:
    document = container.sessions.get(tenant, SessionId(session_id)).document_image
    assert document is not None
    container.face_match.script_faces(document, faces, partial_match=partial)
    return _submit_selfie(container, tenant, upload, session_id, similarity=similarity)


def _face_check(container: Container, tenant: TenantId, session_id: str) -> str:
    events = _events(container, tenant, session_id, "STEP_COMPLETED")
    event = next(e for e in events if e.attributes["step_id"] == "biometric_matching")
    return str(event.attributes["document_face_check"])


@pytest.mark.parametrize(
    ("faces", "partial", "expected"),
    [
        ([_FAR], False, "OUTSIDE"),  # retrato tapado y cara fuera del documento
        ([_PORTRAIT, _FAR], True, "OUTSIDE"),  # cara propia junto al retrato visible
        ([_PORTRAIT, _GHOST], True, "INSIDE"),  # fantasma bajo el umbral
        (None, False, "NO_GEOMETRY"),
        ((), False, "NO_PORTRAIT"),
        ([BoundingBox(0.40, 0.25, 0.02, 0.02)], False, "IMPLAUSIBLE_SIZE"),
    ],
)
def test_an_unconfirmed_portrait_goes_to_review(
    container: Container,
    tenant: TenantId,
    upload: Any,
    faces: Any,
    partial: bool,
    expected: str,
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _selfie_on_scripted_faces(
        container, tenant, upload, session_id, faces, partial=partial
    )
    assert result.matched is False
    assert result.steps["biometric_matching"] == str(StepState.INCONCLUSIVE)
    assert _face_check(container, tenant, session_id) == expected
    decision = _resolve(container, tenant, session_id)
    assert decision.state == str(SessionState.PENDING_REVIEW)
    assert decision.review_case_id is not None
    codes = {r["code"] for r in decision.reasons}
    expected_codes = {_REASON_BY_CHECK[expected]} - {"FACE_PORTRAIT_UNCONFIRMED"}
    if partial:
        expected_codes.add("FACE_PARTIAL_MATCH")
    assert {code for code in codes if code.startswith(("FACE_P", "FACE_N"))} == expected_codes
    case = container.human_review.get_case(tenant, decision.review_case_id)
    assert case is not None and expected_codes <= set(case.reasons)
    printed = str(case.reasons) + str(decision.reasons)
    for hidden in ("BoundingBox", "ERIKSSON", CLAIMS["id_number"]):
        assert hidden not in printed


def test_data_repeated_around_the_face_locates_nothing(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    printed = _with_field_lines(_with_field_lines(TD1_CANONICAL, CLAIMS), CLAIMS)
    ref, digest, size = upload(container, tenant, f"sessions/{session_id}/DOC_FRONT", b"doc")
    container.ocr.script(ref, printed)
    container.mrz.script(ref, TD1_CANONICAL)
    container.llm.script("MX/INE_2019", dict(CLAIMS))
    SubmitDocument(container).execute(
        _document_command(
            tenant, session_id, "DOC_FRONT", f"sessions/{session_id}/DOC_FRONT", digest, size
        )
    )
    assert container.sessions.get(tenant, SessionId(session_id)).document_text_area is None
    result = _submit_selfie(container, tenant, upload, session_id)
    assert result.matched is False
    assert _face_check(container, tenant, session_id) == "NO_GEOMETRY"


def test_a_match_inside_the_document_goes_to_review_with_the_switch_off(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    off = dataclasses.replace(container.settings, document_face_auto_match=False)
    object.__setattr__(container, "settings", off)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _submit_selfie(container, tenant, upload, session_id)
    assert result.matched is False and result.grey_band is False
    assert result.steps["biometric_matching"] == str(StepState.INCONCLUSIVE)
    assert _face_check(container, tenant, session_id) == "INSIDE"
    decision = _resolve(container, tenant, session_id)
    assert decision.state == str(SessionState.PENDING_REVIEW)
    case = container.human_review.get_case(tenant, decision.review_case_id)
    assert case is not None and "FACE_PORTRAIT_UNCONFIRMED" in case.reasons


@pytest.mark.parametrize(
    "faces",
    [
        [_PORTRAIT, _GHOST],
        # Límite documentado: una foto pegada sobre el retrato ocupa su lugar y pasa el filtro.
        [_PORTRAIT],
    ],
    ids=["retrato-y-fantasma", "foto-pegada-sobre-el-retrato"],
)
def test_faces_inside_the_document_are_approved_with_the_switch_on(
    container: Container, tenant: TenantId, upload: Any, faces: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    result = _selfie_on_scripted_faces(container, tenant, upload, session_id, faces)
    assert result.matched is True
    assert result.steps["biometric_matching"] == str(StepState.SUCCEEDED)
    assert _face_check(container, tenant, session_id) == "INSIDE"
    assert _resolve(container, tenant, session_id).state == str(SessionState.RETAINED)


def test_neither_the_audit_nor_the_evidence_carry_boxes_or_field_values(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _selfie_on_scripted_faces(container, tenant, upload, session_id, [_FAR])
    stored = container.sessions.get(tenant, SessionId(session_id))
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    text = str([dict(e.attributes) for e in trail]) + str(
        [(dict(e.scores), dict(e.thresholds)) for e in stored.evidences]
    )
    for hidden in ("target_faces", "text_area", "BoundingBox", "ERIKSSON", CLAIMS["id_number"]):
        assert hidden not in text


@pytest.mark.parametrize(
    ("faces", "partial", "released"),
    [([_FAR], False, True), ([_PORTRAIT, _FAR], True, False)],
    ids=["coincidencia-por-confirmar", "coincidencia-parcial"],
)
def test_a_match_pending_review_is_not_a_rejection_if_saving_fails(
    container: Container,
    tenant: TenantId,
    upload: Any,
    monkeypatch: pytest.MonkeyPatch,
    faces: Any,
    partial: bool,
    released: bool,
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)

    real = container.sessions.save_with_audit

    def _down(session: Any, events: Any, **kwargs: Any) -> Any:
        # La creación de la prueba de vida sí se guarda: el fallo es del resultado.
        if any(str(e.event_type) == "LIVENESS_SESSION_CREATED" for e in events):
            return real(session, events, **kwargs)
        raise ConcurrencyError("no se pudo guardar")

    monkeypatch.setattr(container.sessions, "save_with_audit", _down)
    with pytest.raises(ConcurrencyError):
        _selfie_on_scripted_faces(container, tenant, upload, session_id, faces, partial=partial)
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert (stored.attributes["liveness"].get("released") is True) is released


@pytest.mark.parametrize("issuer", ["SIGNALS_ONLY", "MIDDLEWARE"])
def test_turning_the_switch_off_reaches_a_match_that_had_already_passed(
    container: Container, tenant: TenantId, upload: Any, issuer: str
) -> None:
    container.config.register_tenant(tenant, {"jurisdiction": "MX", "decision_issuer": issuer})
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    selfie = _submit_selfie(container, tenant, upload, session_id)
    assert selfie.matched is True
    off = dataclasses.replace(container.settings, document_face_auto_match=False)
    object.__setattr__(container, "settings", off)
    decision = _resolve(container, tenant, session_id)
    assert decision.issuer == issuer
    assert decision.state == str(SessionState.PENDING_REVIEW)
    assert decision.review_case_id is not None
    assert "FACE_PORTRAIT_UNCONFIRMED" in {r["code"] for r in decision.reasons}


def test_the_reviewer_receives_the_images_of_the_session(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _selfie_on_scripted_faces(container, tenant, upload, session_id, [_FAR])
    _resolve(container, tenant, session_id)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read"])
    case = HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is not None
    stored = container.sessions.get(tenant, SessionId(session_id))
    keys = {artifact.ref.key for artifact in stored.artifacts}
    # El doble usa la misma clave para la selfie y la foto de la prueba de vida.
    assert len(case.artifact_urls) == len(stored.artifacts) == 3
    assert all(any(key in url for url in case.artifact_urls) for key in keys)


def test_no_area_is_kept_when_the_read_image_is_not_the_bound_one(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.ports.imaging import AlignmentResult

    session_id = _start(container).session_id
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"doc")
    other = upload(container, tenant, f"sessions/{session_id}/enderezada", b"doc:recta")[0]
    container.alignment.script(
        ref,
        AlignmentResult(
            aligned=other, detected=True, sharpness=0.9, glare=0.05, resolution_px=1500
        ),
    )
    container.ocr.script(other, _with_field_lines(TD1_CANONICAL, CLAIMS))
    container.mrz.script(other, TD1_CANONICAL)
    container.llm.script("MX/INE_2019", dict(CLAIMS))
    SubmitDocument(container).execute(
        _document_command(tenant, session_id, "DOC_FRONT", key, digest, size)
    )
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.document_image is not None and stored.document_image.key == ref.key
    assert stored.document_text_area is None


@pytest.mark.parametrize("outcome", ["APPROVED", "REJECTED"])
def test_with_the_switch_off_a_person_settles_the_match(
    container: Container, tenant: TenantId, upload: Any, outcome: str
) -> None:
    off = dataclasses.replace(container.settings, document_face_auto_match=False)
    object.__setattr__(container, "settings", off)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    opened = _resolve(container, tenant, session_id)
    assert opened.state == str(SessionState.PENDING_REVIEW)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read", "review:resolve"])
    review = HandleManualReview(container)
    case = review.assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is not None and case.case_id == opened.review_case_id
    resolution = review.resolve(
        ResolveCaseCommand(
            tenant_id=tenant.value,
            case_id=case.case_id,
            reviewer="ana",
            outcome=outcome,
            principal=TEST_PRINCIPAL,
        )
    )
    assert resolution.outcome == outcome
    assert resolution.session_state == str(SessionState.RETAINED)


@pytest.mark.parametrize("assigned", [False, True], ids=["pendiente", "asignado"])
def test_a_session_in_review_is_only_settled_by_the_reviewer(
    container: Container, tenant: TenantId, upload: Any, assigned: bool
) -> None:
    off = dataclasses.replace(container.settings, document_face_auto_match=False)
    object.__setattr__(container, "settings", off)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    opened = _resolve(container, tenant, session_id)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read", "review:resolve"])
    review = HandleManualReview(container)
    assign = AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    case = review.assign_next(assign) if assigned else None
    before = container.sessions.get(tenant, SessionId(session_id))
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    again = ResolveDecisionCommand(
        tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
    )

    for switch_on in (False, True):
        settings = dataclasses.replace(off, document_face_auto_match=switch_on)
        object.__setattr__(container, "settings", settings)
        with pytest.raises(DomainError, match="revisión humana") as error:
            ResolveDecision(container).execute(again)
        assert error.value.http_status == 409
    assert container.sessions.get(tenant, SessionId(session_id)) == before
    assert container.sessions.audit_trail(tenant, SessionId(session_id)) == trail

    case = case or review.assign_next(assign)
    assert case is not None and case.case_id == opened.review_case_id
    resolution = review.resolve(
        ResolveCaseCommand(
            tenant_id=tenant.value,
            case_id=case.case_id,
            reviewer="ana",
            outcome="APPROVED",
            principal=TEST_PRINCIPAL,
        )
    )
    assert resolution.session_state == str(SessionState.RETAINED)


class _UnreadableDocument:
    """Almacén que falla al leer el anverso con un error que no es ausencia."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def get(self, tenant_id: TenantId, ref: Any) -> bytes:
        if ref.key.endswith("/DOC_FRONT"):
            raise ProviderUnavailableError("almacén caído", provider_id="s3")
        return bytes(self._inner.get(tenant_id, ref))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_a_failed_liveness_is_saved_even_if_the_document_cannot_be_read(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    object.__setattr__(container, "storage", _UnreadableDocument(container.storage))

    result = _submit_selfie(container, tenant, upload, session_id, liveness_score=0.20)

    assert result.liveness_passed is False
    assert str(StepState.NEGATIVE) in result.steps.values()
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert set(result.evidence_ids) <= {e.evidence_id for e in stored.evidences}
    assert result.evidence_ids


def test_a_missing_reference_photo_is_saved_even_if_the_document_cannot_be_read(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    object.__setattr__(container, "storage", _UnreadableDocument(container.storage))

    result, spy = _submit_selfie_without_reference(container, tenant, upload, session_id)

    assert spy.calls == 0
    assert result.steps["biometric_matching"] == str(StepState.NEGATIVE)


def test_a_blocked_face_match_is_saved_without_reading_the_document(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _scripted_document(container, tenant, upload, session_id, confidence=0.30)
    assert container.sessions.get(tenant, SessionId(session_id)).document_image is not None
    object.__setattr__(container, "storage", _UnreadableDocument(container.storage))

    result = _submit_selfie(container, tenant, upload, session_id)

    assert result.liveness_passed is True
    assert "biometric_matching" not in result.steps
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert result.evidence_ids
    assert set(result.evidence_ids) <= {e.evidence_id for e in stored.evidences}


# --------------------------------------------------------------------------
# MRZ con una fecha ilegible
# --------------------------------------------------------------------------

_UNREADABLE_DATES = [
    "AB01012F1204159UTO<<<<<<<<<<<6",
    "7408122FAB01019UTO<<<<<<<<<<<6",
    "7413402F1204159UTO<<<<<<<<<<<6",
]
#: El mismo ejemplo con el dígito de control de la fecha de nacimiento cambiado.
_WRONG_CHECK_DIGIT = "7408123F1204159UTO<<<<<<<<<<<6"


def _mrz_with_dates(line: str) -> str:
    first, _, third = TD1_CANONICAL.split("\n")
    return "\n".join([first, line, third])


def _mrz_outcome(container: Container, tenant: TenantId, upload: Any, line: str) -> Any:
    session_id = _start(container).session_id
    sent = _submit_document(container, tenant, upload, session_id, mrz_text=_mrz_with_dates(line))
    _submit_selfie(container, tenant, upload, session_id)
    decision = _resolve(container, tenant, session_id)
    return (
        sent.steps,
        sent.mrz_valid,
        decision.state,
        decision.outcome,
        [reason["code"] for reason in decision.reasons],
    )


@pytest.mark.parametrize("line", _UNREADABLE_DATES)
def test_an_mrz_with_an_unreadable_date_ends_like_one_with_a_wrong_check_digit(
    container: Container, tenant: TenantId, upload: Any, line: str
) -> None:
    unreadable = _mrz_outcome(container, tenant, upload, line)
    assert unreadable == _mrz_outcome(container, tenant, upload, _WRONG_CHECK_DIGIT)
    assert unreadable[0]["mrz_parse"] == str(StepState.NEGATIVE)
    assert unreadable[2] == str(SessionState.PENDING_REVIEW)


def test_an_unreadable_front_mrz_is_contrasted_again_when_the_back_arrives(
    container: Container, tenant: TenantId, upload: Any, flow_spec_document: dict[str, Any]
) -> None:
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueTrueTrueTrueTrue"]
    steps = {s["id"]: s for s in document["steps"]}
    steps["mrz_parse"]["depends_on"] = ["data_extraction_ocr"]
    document["metadata"]["version"] = "9.0.0"
    container.spec_registry.publish(FlowSpec.parse(document))
    session_id = _start(container).session_id
    mrz_text = _mrz_with_dates(_UNREADABLE_DATES[0])
    _submit_document(container, tenant, upload, session_id, mrz_text=mrz_text)

    back, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_BACK", b"imagen-dorso")
    container.ocr.script(back, "TEXTO DEL DORSO")
    sent = _submit_back(container, tenant, upload, session_id)

    assert sent.steps["cross_field_validation"] == str(StepState.NEGATIVE)
    assert sent.mrz_valid is False


def test_only_the_dates_of_the_mrz_are_forgiven(
    container: Container, tenant: TenantId, upload: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Una petición mal formada o un error del lector que no es de lectura siguen dando 400."""
    session_id = _start(container).session_id
    with pytest.raises(ValidationError):
        SubmitDocument(container).execute(
            _document_command(tenant, session_id, "NOPE", "k", "0" * 64, 1)
        )

    def _rejects(*args: Any, **kwargs: Any) -> Any:
        raise ValidationError("referencia inválida", field="ref")

    monkeypatch.setattr(type(container.mrz), "read", _rejects)
    with pytest.raises(ValidationError, match="referencia inválida"):
        _submit_document(container, tenant, upload, session_id)


# --------------------------------------------------------------------------
# Número de documento distinto entre la MRZ y lo extraído
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changed", "cross", "state"),
    [
        ({"id_number": "D23145891"}, StepState.NEGATIVE, SessionState.PENDING_REVIEW),
        ({"first_name": "ANNA MARIE"}, StepState.SUCCEEDED, SessionState.RETAINED),
        ({"id_number": "d23145890<<<"}, StepState.SUCCEEDED, SessionState.RETAINED),
    ],
    ids=["number-one-character", "name-one-character", "number-format-only"],
)
def test_one_different_character_in_the_document_number_goes_to_review(
    container: Container,
    tenant: TenantId,
    upload: Any,
    changed: dict[str, str],
    cross: StepState,
    state: SessionState,
) -> None:
    session_id = _start(container).session_id
    sent = _submit_document(container, tenant, upload, session_id, claims={**CLAIMS, **changed})
    assert sent.steps["cross_field_validation"] == str(cross)
    _submit_selfie(container, tenant, upload, session_id)
    assert _resolve(container, tenant, session_id).state == str(state)


# --------------------------------------------------------------------------
# Revisión humana y cadena de auditoría
# --------------------------------------------------------------------------


def _case_assigned_to_ana(container: Container, tenant: TenantId, upload: Any) -> tuple[str, str]:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id, similarity=0.78)
    _resolve(container, tenant, session_id)
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read", "review:resolve"])
    case = HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is not None
    return session_id, case.case_id


def _resolve_case(container: Container, tenant: TenantId, case_id: str, outcome: str) -> Any:
    return HandleManualReview(container).resolve(
        ResolveCaseCommand(
            tenant_id=tenant.value,
            case_id=case_id,
            reviewer="ana",
            outcome=outcome,
            principal=TEST_PRINCIPAL,
        )
    )


@pytest.mark.parametrize("outcome", ["APPROVED", "REJECTED"])
@pytest.mark.parametrize("damage", ["altered-event", "sequence-gap"])
def test_manual_review_requires_an_intact_audit_chain(
    container: Container, tenant: TenantId, upload: Any, damage: str, outcome: str
) -> None:
    session_id, case_id = _case_assigned_to_ana(container, tenant, upload)
    trail = container.sessions._audit[(tenant.value, session_id)]  # type: ignore[attr-defined]
    if damage == "altered-event":
        trail[0] = dataclasses.replace(trail[0], actor="atacante")
    else:
        del trail[1]
    before = container.sessions.get(tenant, SessionId(session_id))
    events = list(trail)

    with pytest.raises(AuditChainError):
        _resolve_case(container, tenant, case_id, outcome)

    assert container.sessions.get(tenant, SessionId(session_id)) == before
    assert trail == events
    case = container.human_review.get_case(tenant, case_id)
    assert case is not None and case.state != "RESOLVED"


@pytest.mark.parametrize("outcome", ["APPROVED", "REJECTED"])
def test_manual_review_resolves_a_session_with_an_intact_chain(
    container: Container, tenant: TenantId, upload: Any, outcome: str
) -> None:
    session_id, case_id = _case_assigned_to_ana(container, tenant, upload)
    assert _resolve_case(container, tenant, case_id, outcome).outcome == outcome
    verify_chain(container.sessions.audit_trail(tenant, SessionId(session_id)))


# --------------------------------------------------------------------------
# El número de documento no cabe en ninguna tolerancia
# --------------------------------------------------------------------------


@pytest.mark.parametrize("tolerance", [1, 2])
@pytest.mark.parametrize(
    ("changed", "state"),
    [
        ({"id_number": "D23145891"}, SessionState.PENDING_REVIEW),
        ({"birth_date": "1974-08-13"}, SessionState.RETAINED),
    ],
    ids=["document-number", "other-field"],
)
def test_no_tolerance_admits_a_different_document_number(
    container: Container,
    tenant: TenantId,
    upload: Any,
    tolerance: int,
    changed: dict[str, str],
    state: SessionState,
) -> None:
    thresholds = {"max_cross_field_discrepancies": tolerance, "max_minor_discrepancies": tolerance}
    container.config.register_tenant(
        tenant,
        {"jurisdiction": "MX", "decision_issuer": "MIDDLEWARE", "thresholds": thresholds},
    )
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, claims={**CLAIMS, **changed})
    _submit_selfie(container, tenant, upload, session_id)
    assert _resolve(container, tenant, session_id).state == str(state)


# --------------------------------------------------------------------------
# País y nivel de aseguramiento: nada de texto libre
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("country", "Juana Perez 4567890"),
        ("country", "mx"),
        ("country", "*"),
        ("country", ""),
        ("tier", "Juana Perez 4567890"),
        ("tier", "*"),
    ],
)
def test_start_session_rejects_free_text_in_country_and_tier(
    container: Container, tenant: TenantId, name: str, value: str
) -> None:
    with pytest.raises(ValidationError) as excinfo:
        _start(container, **{name: value})
    assert excinfo.value.details == {"field": name}
    assert "Juana" not in str(excinfo.value)
    assert container.sessions.list_session_ids(tenant) == ()


# --------------------------------------------------------------------------
# Un control que nadie ejecuta nunca se aprueba solo
# --------------------------------------------------------------------------


def _ready_to_decide(container: Container, tenant: TenantId, upload: Any, *extra: Step) -> str:
    """Flujo completo; los pasos `extra` entran a la sesión sin pasar por el validador."""
    session_id = _start(container).session_id
    if extra:
        session = container.sessions.get(tenant, SessionId(session_id))
        container.sessions.save(dataclasses.replace(session, steps=(*session.steps, *extra)))
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    return session_id


@pytest.mark.parametrize("issuer", ["MIDDLEWARE", "SIGNALS_ONLY"])
@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("capability", sorted(set(Capability) - EXECUTABLE_CAPABILITIES), ids=str)
def test_a_step_that_nobody_runs_sends_the_session_to_review(
    container: Container,
    tenant: TenantId,
    upload: Any,
    capability: Capability,
    required: bool,
    issuer: str,
) -> None:
    container.config.register_tenant(tenant, {"jurisdiction": "MX", "decision_issuer": issuer})
    step = Step(step_id="extra_control", capability=capability, required=required)
    session_id = _ready_to_decide(container, tenant, upload, step)

    decision = _resolve(container, tenant, session_id)

    assert decision.state == str(SessionState.PENDING_REVIEW)
    assert decision.outcome != str(DecisionOutcome.APPROVED)
    assert "STEP_NOT_EXECUTED" in {reason["code"] for reason in decision.reasons}
    (opened,) = _events(container, tenant, session_id, "REVIEW_OPENED")
    assert "STEP_NOT_EXECUTED" in opened.attributes["reasons"]


def test_a_flow_with_only_executable_steps_is_decided_as_before(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _ready_to_decide(container, tenant, upload)
    before = len(container.sessions.audit_trail(tenant, SessionId(session_id)))

    decision = _resolve(container, tenant, session_id)

    assert [reason["code"] for reason in decision.reasons] == ["DEFAULT_POLICY"]
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert [str(e.event_type) for e in trail[before:]] == ["DECISION_ISSUED", "RETENTION_APPLIED"]


# --------------------------------------------------------------------------
# Auditoría borrada o sin su evento inicial
# --------------------------------------------------------------------------


def _damage_start(container: Container, tenant: TenantId, session_id: str, damage: str) -> None:
    """Borra la auditoría entera, o su inicio dejando un resto bien encadenado."""
    trail = container.sessions._audit[(tenant.value, session_id)]  # type: ignore[attr-defined]
    rest = [] if damage == "empty" else trail[1:]
    trail.clear()
    chain = AuditChain(tenant.value, session_id)
    trail.extend(
        chain.append(e.event_type, actor=e.actor, attributes=dict(e.attributes)) for e in rest
    )


@pytest.mark.parametrize("damage", ["empty", "without-genesis"])
def test_the_automatic_decision_requires_the_genesis_event(
    container: Container, tenant: TenantId, upload: Any, damage: str
) -> None:
    session_id = _ready_to_decide(container, tenant, upload)
    _to_processing(container, tenant, session_id)
    _damage_start(container, tenant, session_id, damage)
    before = container.sessions.get(tenant, SessionId(session_id))
    events = container.sessions.audit_trail(tenant, SessionId(session_id))

    with pytest.raises(AuditChainError) as excinfo:
        ResolveDecision(container).execute(
            ResolveDecisionCommand(
                tenant_id=tenant.value, session_id=session_id, principal=TEST_PRINCIPAL
            )
        )

    assert excinfo.value.code == "OG_AUDIT_CHAIN"
    assert container.sessions.get(tenant, SessionId(session_id)) == before
    assert container.sessions.audit_trail(tenant, SessionId(session_id)) == events


@pytest.mark.parametrize("damage", ["empty", "without-genesis"])
def test_the_manual_review_requires_the_genesis_event(
    container: Container, tenant: TenantId, upload: Any, damage: str
) -> None:
    session_id, case_id = _case_assigned_to_ana(container, tenant, upload)
    _damage_start(container, tenant, session_id, damage)
    before = container.sessions.get(tenant, SessionId(session_id))
    events = container.sessions.audit_trail(tenant, SessionId(session_id))

    with pytest.raises(AuditChainError):
        _resolve_case(container, tenant, case_id, "APPROVED")

    assert container.sessions.get(tenant, SessionId(session_id)) == before
    assert container.sessions.audit_trail(tenant, SessionId(session_id)) == events


# --------------------------------------------------------------------------
# MRZ ilegible con el paso declarado: nunca se aprueba sola
# --------------------------------------------------------------------------

#: Texto que el lector no reconoce como zona de lectura mecánica.
_NO_MRZ_TEXT = "SIN ZONA DE LECTURA"


def _middleware(container: Container, tenant: TenantId, **thresholds: Any) -> None:
    """Emisor propio: así una sesión sin reparos termina aprobada y no solo señalada."""
    config: dict[str, Any] = {"jurisdiction": "MX", "decision_issuer": "MIDDLEWARE"}
    if thresholds:
        config["thresholds"] = thresholds
    container.config.register_tenant(tenant, config)


def _publish_variant(container: Container, document: dict[str, Any]) -> None:
    document["metadata"]["version"] = "9.0.0"
    container.spec_registry.publish(FlowSpec.parse(document))


def _decide_after_selfie(
    container: Container, tenant: TenantId, upload: Any, session_id: str
) -> tuple[str, str, list[tuple[str, str | None]]]:
    _submit_selfie(container, tenant, upload, session_id)
    result = _resolve(container, tenant, session_id)
    return result.state, result.outcome, [(r["code"], r["kind"]) for r in result.reasons]


def _assert_review_for(
    outcome: tuple[str, str, list[tuple[str, str | None]]], code: str, kind: EvidenceKind
) -> None:
    state, verdict, reasons = outcome
    assert state == str(SessionState.PENDING_REVIEW)
    assert verdict == str(DecisionOutcome.MANUAL_REVIEW)
    assert reasons == [(code, str(kind))]


def test_an_unreadable_front_mrz_goes_to_review_with_a_single_reason(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant)
    session_id = _start(container).session_id
    sent = _submit_document(container, tenant, upload, session_id, mrz_text=_NO_MRZ_TEXT)
    assert sent.steps["mrz_parse"] == str(StepState.SKIPPED)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.MRZ,
    )


def test_an_unreadable_back_mrz_goes_to_review_with_a_single_reason(
    container: Container, tenant: TenantId, upload: Any, flow_spec_document: dict[str, Any]
) -> None:
    _middleware(container, tenant)
    _publish_variant(
        container, dict(_two_face_variants(flow_spec_document))["dos caras TrueFalseTrueTrueTrue"]
    )
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    back, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_BACK", b"imagen-dorso")
    container.ocr.script(back, "TEXTO DEL DORSO")
    sent = _submit_back(container, tenant, upload, session_id)
    assert sent.steps["mrz_parse"] == str(StepState.SKIPPED)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.MRZ,
    )


def test_an_optional_back_that_never_arrives_goes_to_review(
    container: Container, tenant: TenantId, upload: Any, flow_spec_document: dict[str, Any]
) -> None:
    _middleware(container, tenant)
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueFalseTrueTrueTrue"]
    for step in document["steps"]:
        if step["id"] in {"data_extraction_ocr_back", "mrz_parse", "cross_field_validation"}:
            step["required"] = False
    _publish_variant(container, document)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.MRZ,
    )


@pytest.mark.parametrize("require_mrz", [True, False])
def test_a_failed_reread_leaves_no_cross_check_and_goes_to_review(
    container: Container,
    tenant: TenantId,
    upload: Any,
    flow_spec_document: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    require_mrz: bool,
) -> None:
    """La MRZ del anverso se leyó, pero al cruzarla con el dorso ya no se puede releer."""
    _middleware(container, tenant, require_mrz=require_mrz)
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueFalseTrueTrueTrue"]
    steps = {s["id"]: s for s in document["steps"]}
    steps["mrz_parse"]["depends_on"] = ["data_extraction_ocr"]
    steps["cross_field_validation"]["depends_on"].append("data_extraction_ocr_back")
    _publish_variant(container, document)
    session_id = _start(container).session_id
    sent = _submit_document(container, tenant, upload, session_id)
    assert sent.steps["mrz_parse"] == str(StepState.SUCCEEDED)
    assert "cross_field_validation" not in sent.steps

    def _unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise MrzParseError("no se localizó una MRZ en la imagen")

    monkeypatch.setattr(container.mrz, "read", _unreadable)
    back, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_BACK", b"imagen-dorso")
    container.ocr.script(back, "TEXTO DEL DORSO")
    sent = _submit_back(container, tenant, upload, session_id)
    assert sent.steps["cross_field_validation"] == str(StepState.SKIPPED)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.CROSS_FIELD,
    )


@pytest.mark.parametrize("require_mrz", [True, False])
@pytest.mark.parametrize("number", ["", "---"])
def test_a_document_number_that_was_not_compared_goes_to_review(
    container: Container, tenant: TenantId, upload: Any, number: str, require_mrz: bool
) -> None:
    _middleware(container, tenant, require_mrz=require_mrz)
    session_id = _start(container).session_id
    sent = _submit_document(
        container, tenant, upload, session_id, claims={**CLAIMS, "id_number": number}
    )
    assert sent.steps["cross_field_validation"] == str(StepState.SKIPPED)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "INCONCLUSIVE_STEP",
        EvidenceKind.CROSS_FIELD,
    )


def test_a_merchant_that_turns_the_requirement_off_approves_an_unreadable_mrz(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant, require_mrz=False)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, mrz_text=_NO_MRZ_TEXT)
    _, verdict, _ = _decide_after_selfie(container, tenant, upload, session_id)
    assert verdict == str(DecisionOutcome.APPROVED)


def test_a_flow_without_the_mrz_step_is_approved_as_before(
    container: Container, tenant: TenantId, upload: Any, flow_spec_document: dict[str, Any]
) -> None:
    _middleware(container, tenant)
    _publish_variant(container, without_mrz(flow_spec_document))
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _, verdict, _ = _decide_after_selfie(container, tenant, upload, session_id)
    assert verdict == str(DecisionOutcome.APPROVED)


def test_a_partial_threshold_configuration_still_requires_the_mrz(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant, liveness_min=0.95)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, mrz_text=_NO_MRZ_TEXT)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.MRZ,
    )


#: Valores escritos a mano que no son el `False` booleano: no apagan el control.
_NOT_A_REAL_FALSE = [0, 0.0, "0", "false", None, []]


@pytest.mark.parametrize("stored", _NOT_A_REAL_FALSE, ids=repr)
def test_only_a_real_false_turns_off_the_mrz_requirement(
    container: Container, tenant: TenantId, upload: Any, stored: Any
) -> None:
    _middleware(container, tenant, require_mrz=stored)
    assert container.config.get_thresholds(tenant)["require_mrz"] is True
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, mrz_text=_NO_MRZ_TEXT)
    _assert_review_for(
        _decide_after_selfie(container, tenant, upload, session_id),
        "MISSING_REQUIRED_EVIDENCE",
        EvidenceKind.MRZ,
    )


@pytest.mark.parametrize("tolerance", [0, 1, 5])
def test_an_uncompared_document_number_goes_to_review_whatever_else_differs(
    container: Container, tenant: TenantId, upload: Any, tolerance: int
) -> None:
    _middleware(container, tenant, max_cross_field_discrepancies=tolerance)
    session_id = _start(container).session_id
    changed = {**CLAIMS, "id_number": "", "last_name": "OTRO"}
    sent = _submit_document(container, tenant, upload, session_id, claims=changed)
    assert sent.steps["cross_field_validation"] == str(StepState.SKIPPED)
    assert "last_name" in sent.discrepancies
    state, _, reasons = _decide_after_selfie(container, tenant, upload, session_id)
    assert state == str(SessionState.PENDING_REVIEW)
    assert ("INCONCLUSIVE_STEP", str(EvidenceKind.CROSS_FIELD)) in reasons


# --------------------------------------------------------------------------
# El revisor ve a qué se refiere cada motivo
# --------------------------------------------------------------------------


def _detail(
    code: str,
    kind: EvidenceKind | None = None,
    capability: Capability | None = None,
    field_name: str | None = None,
) -> dict[str, str | None]:
    return {
        "code": code,
        "kind": None if kind is None else str(kind),
        "capability": None if capability is None else str(capability),
        "field_name": field_name,
    }


def _review_details(
    container: Container, tenant: TenantId, session_id: str
) -> list[dict[str, Any]]:
    """Detalles del caso que recibe el revisor, iguales a los del evento `REVIEW_OPENED`."""
    container.authorization.grant(TEST_PRINCIPAL, tenant, ["review:read", "review:resolve"])
    case = HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=TEST_PRINCIPAL)
    )
    assert case is not None
    (opened,) = _events(container, tenant, session_id, "REVIEW_OPENED")
    view = case.as_dict()
    assert view["reason_details"] == opened.attributes["reason_details"]
    assert view["reasons"] == opened.attributes["reasons"]
    assert view["reasons"] == [detail["code"] for detail in view["reason_details"]]
    written = json.dumps([view, dict(opened.attributes)])
    for secret in ("D23145890", "D23145891", "<<<", "ERIKSSON"):
        assert secret not in written
    return list(view["reason_details"])


def _decided_details(
    container: Container, tenant: TenantId, upload: Any, session_id: str
) -> list[dict[str, Any]]:
    _decide_after_selfie(container, tenant, upload, session_id)
    return _review_details(container, tenant, session_id)


def test_the_review_says_that_the_mrz_is_missing(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, mrz_text=_NO_MRZ_TEXT)
    assert _decided_details(container, tenant, upload, session_id) == [
        _detail("MISSING_REQUIRED_EVIDENCE", EvidenceKind.MRZ)
    ]


def test_the_review_says_that_the_number_was_not_compared(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, claims={**CLAIMS, "id_number": ""})
    assert _decided_details(container, tenant, upload, session_id) == [
        _detail("INCONCLUSIVE_STEP", EvidenceKind.CROSS_FIELD)
    ]


def test_the_review_says_that_the_cross_check_is_missing_after_a_failed_reread(
    container: Container,
    tenant: TenantId,
    upload: Any,
    flow_spec_document: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _middleware(container, tenant)
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueFalseTrueTrueTrue"]
    steps = {s["id"]: s for s in document["steps"]}
    steps["mrz_parse"]["depends_on"] = ["data_extraction_ocr"]
    steps["cross_field_validation"]["depends_on"].append("data_extraction_ocr_back")
    _publish_variant(container, document)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)

    def _unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise MrzParseError("no se localizó una MRZ en la imagen")

    monkeypatch.setattr(container.mrz, "read", _unreadable)
    back, _, _ = upload(container, tenant, f"sessions/{session_id}/DOC_BACK", b"imagen-dorso")
    container.ocr.script(back, "TEXTO DEL DORSO")
    _submit_back(container, tenant, upload, session_id)
    assert _decided_details(container, tenant, upload, session_id) == [
        _detail("MISSING_REQUIRED_EVIDENCE", EvidenceKind.CROSS_FIELD)
    ]


def test_the_review_says_which_capability_was_not_run(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant)
    step = Step(step_id="extra_control", capability=Capability.AML_SCREENING, required=True)
    session_id = _ready_to_decide(container, tenant, upload, step)
    _resolve(container, tenant, session_id)
    assert _review_details(container, tenant, session_id) == [
        _detail("STEP_NOT_EXECUTED", capability=Capability.AML_SCREENING)
    ]


@pytest.mark.parametrize(
    ("changed", "field_name"),
    [({"id_number": "D23145891"}, "document_number"), ({"birth_date": "1980-01-01"}, None)],
    ids=["document-number", "birth-date"],
)
def test_the_review_says_whether_the_document_number_differs(
    container: Container,
    tenant: TenantId,
    upload: Any,
    changed: dict[str, str],
    field_name: str | None,
) -> None:
    _middleware(container, tenant)
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id, claims={**CLAIMS, **changed})
    assert _decided_details(container, tenant, upload, session_id) == [
        _detail("DOC_INCOHERENT", EvidenceKind.CROSS_FIELD, field_name=field_name)
    ]


def test_the_review_names_the_number_even_within_a_wide_tolerance(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    _middleware(container, tenant, max_cross_field_discrepancies=5)
    session_id = _start(container).session_id
    changed = {**CLAIMS, "id_number": "D23145891"}
    _submit_document(container, tenant, upload, session_id, claims=changed)
    assert _decided_details(container, tenant, upload, session_id) == [
        _detail("DOC_INCOHERENT", EvidenceKind.CROSS_FIELD, field_name="document_number")
    ]


def _details_of(*reasons: DecisionReason) -> list[dict[str, Any]]:
    decision = Decision(
        outcome=DecisionOutcome.MANUAL_REVIEW,
        issuer=DecisionIssuer.MIDDLEWARE,
        source=DecisionSource.AUTOMATED_POLICY,
        reasons=reasons,
    )
    return [detail.as_dict() for detail in _review_reasons(decision)]


def test_the_worst_ocr_field_is_not_copied_to_the_review() -> None:
    reason = DecisionReason(
        code="OCR_LOW_CONFIDENCE", kind=EvidenceKind.OCR, field_name="document_number"
    )
    assert _details_of(reason) == [_detail("OCR_LOW_CONFIDENCE", EvidenceKind.OCR)]


def test_reasons_that_look_the_same_to_the_reviewer_give_one_detail() -> None:
    first = DecisionReason(code="INCONCLUSIVE_STEP", kind=EvidenceKind.OCR, observed=0.1)
    second = dataclasses.replace(first, observed=0.2)
    assert _details_of(first, second) == [_detail("INCONCLUSIVE_STEP", EvidenceKind.OCR)]
