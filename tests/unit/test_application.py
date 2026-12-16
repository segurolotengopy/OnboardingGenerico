"""Pruebas de los casos de uso contra los adaptadores en memoria."""

from __future__ import annotations

import dataclasses
import threading
from typing import Any

import pytest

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
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import DecisionOutcome, SessionState, StepState
from onboarding_generico.domain.events import verify_chain
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import (
    AuthorizationError,
    CapabilityNotProvisionedError,
    ConcurrencyError,
    DomainError,
    NoApplicableFlowSpecError,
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
    container.ocr.script(ref, mrz_text)
    container.mrz.script(ref, mrz_text)
    container.llm.script("MX/INE_2019", dict(claims if claims is not None else CLAIMS))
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
    container.face_match.script(ref, ref, similarity)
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
    decrypted = container.cipher.decrypt_item(tenant, dict(stored["encrypted"]))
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
    container.face_match.script(ref, ref, 0.93)
    return SubmitSelfieCommand(
        tenant_id=tenant.value,
        session_id=session_id,
        object_key=key,
        sha256=digest,
        size_bytes=size,
        liveness_session_id=liveness_session_id,
        principal=TEST_PRINCIPAL,
    )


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
    started = _start_liveness(container, tenant, session_id)
    good = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    missing = dataclasses.replace(good, object_key=f"sessions/{session_id}/SIN-CARGA")
    with pytest.raises(ValidationError) as caught:
        SubmitSelfie(container).execute(missing)
    assert caught.value.details["field"] == "object_key"
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["consumed"] is False
    assert SubmitSelfie(container).execute(good).liveness_passed is True


def test_invalid_id_does_not_reveal_whether_the_upload_exists(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _start_liveness(container, tenant, session_id)
    good = _selfie_command(container, tenant, upload, session_id, "liv-inventado")
    missing = dataclasses.replace(good, object_key=f"sessions/{session_id}/SIN-CARGA")
    for command in (good, missing):
        with pytest.raises(ValidationError) as caught:
            SubmitSelfie(container).execute(command)
        assert caught.value.details["field"] == "liveness_session_id"


def test_concurrent_selfie_during_document_processing_keeps_the_id_consumed(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """`SubmitDocument` guardaba una copia vieja y revertía `consumed` a False."""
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
                    SubmitSelfie(container).execute(command)  # selfie concurrente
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
    assert container.sessions.find(tenant, SessionId(session_id)) is None
    # La constancia de que la sesión existió y fue purgada sobrevive.
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert any(str(event.event_type) == "PURGE_COMPLETED" for event in trail)
    verify_chain(trail)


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
    started = _start_liveness(container, tenant, session_id)
    command = _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
    photo = _photo(container, tenant, session_id, "foto")
    container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
    real = container.liveness

    class _Hook:
        def get_result(self, *args: Any, **kwargs: Any) -> Any:
            result = real.get_result(*args, **kwargs)
            _start_liveness(container, tenant, session_id)  # otro escritor avanza la versión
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


def test_replaced_reference_photo_is_deleted(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    from onboarding_generico.domain.enums import ArtifactSlot

    session_id = _start(container).session_id
    photos = []
    for name in ("foto-1", "foto-2"):
        started = _start_liveness(container, tenant, session_id)
        photo = _photo(container, tenant, session_id, name)
        container.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
        SubmitSelfie(container).execute(
            _selfie_command(container, tenant, upload, session_id, started.provider_session_id)
        )
        photos.append(photo)
    stored = container.sessions.get(tenant, SessionId(session_id))
    reference = stored.artifact(ArtifactSlot.LIVENESS_REFERENCE)
    assert reference is not None and reference.ref.key == photos[1].key
    assert not container.storage.exists(tenant, photos[0])
    assert container.storage.exists(tenant, photos[1])
