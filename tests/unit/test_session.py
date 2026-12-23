"""Pruebas de la máquina de estados y las invariantes de la sesión."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from onboarding_generico.domain.enums import (
    ArtifactSlot,
    Capability,
    DataClass,
    DocumentType,
    EvidenceKind,
    SessionState,
    StepState,
    Verdict,
)
from onboarding_generico.domain.session import (
    ALLOWED_TRANSITIONS,
    PURGED_SUBJECT,
    TERMINAL_STATES,
    OnboardingSession,
    Step,
    build_liveness_reference_artifact,
    build_selfie_artifact,
    liveness_attempt_ref,
)
from onboarding_generico.domain.value_objects import (
    Artifact,
    Evidence,
    FlowSpecRef,
    ObjectRef,
    ProviderRef,
    SubjectRef,
    TenantId,
)
from onboarding_generico.errors import (
    DomainError,
    InvalidStateTransitionError,
    ValidationError,
)

SPEC_REF = FlowSpecRef(key="GLOBAL:demo", version="1.0.0", content_hash="sha256:" + "0" * 64)


def _ref(key: str = "tenants/acme/x") -> ObjectRef:
    return ObjectRef.build(scheme="mem", bucket="b", key=key, sha256="b" * 64)


def _session(steps: tuple[Step, ...] | None = None) -> OnboardingSession:
    return OnboardingSession.start(
        tenant_id=TenantId("acme"),
        subject=SubjectRef("subj-1"),
        country="MX",
        document_type=DocumentType.INE_2019,
        tier="IAL2",
        spec_ref=SPEC_REF,
        steps=steps
        or (
            Step(step_id="align", capability=Capability.DOCUMENT_ALIGNMENT),
            Step(step_id="ocr", capability=Capability.OCR_DOCUMENT, depends_on=("align",)),
        ),
        ttl_seconds=3600,
    )


# --------------------------------------------------------------------------
# Creación
# --------------------------------------------------------------------------


def test_start_sets_created_and_expiry() -> None:
    session = _session()
    assert session.state is SessionState.CREATED
    assert session.version == 1
    assert session.expires_at is not None
    assert session.expires_at - session.created_at == timedelta(seconds=3600)


def test_start_rejects_empty_steps() -> None:
    with pytest.raises(ValidationError):
        OnboardingSession.start(
            tenant_id=TenantId("acme"),
            subject=SubjectRef("s"),
            country="MX",
            document_type=DocumentType.INE_2019,
            tier="IAL2",
            spec_ref=SPEC_REF,
            steps=(),
            ttl_seconds=60,
        )


def test_start_rejects_cycles_and_dangling_dependencies() -> None:
    cyclic = (
        Step(step_id="a", capability=Capability.OCR_DOCUMENT, depends_on=("b",)),
        Step(step_id="b", capability=Capability.OCR_DOCUMENT, depends_on=("a",)),
    )
    with pytest.raises(ValidationError):
        _session(cyclic)

    dangling = (Step(step_id="a", capability=Capability.OCR_DOCUMENT, depends_on=("zz",)),)
    with pytest.raises(ValidationError):
        _session(dangling)


def test_start_rejects_duplicate_step_ids() -> None:
    duplicated = (
        Step(step_id="a", capability=Capability.OCR_DOCUMENT),
        Step(step_id="a", capability=Capability.MRZ_PARSE),
    )
    with pytest.raises(ValidationError):
        _session(duplicated)


# --------------------------------------------------------------------------
# Transiciones
# --------------------------------------------------------------------------


def test_valid_transition_bumps_version() -> None:
    session = _session().transition_to(SessionState.COLLECTING)
    assert session.state is SessionState.COLLECTING
    assert session.version == 2


def test_invalid_transition_raises_with_codes() -> None:
    session = _session()
    with pytest.raises(InvalidStateTransitionError) as excinfo:
        session.transition_to(SessionState.DECIDED)
    assert excinfo.value.code == "OG_INVALID_TRANSITION"
    assert excinfo.value.details["current_state"] == "CREATED"


def test_purged_is_absorbing() -> None:
    assert ALLOWED_TRANSITIONS[SessionState.PURGED] == frozenset()


def test_full_happy_path_to_retained() -> None:
    session = _session()
    session = session.transition_to(SessionState.COLLECTING)
    session = session.transition_to(SessionState.PROCESSING)
    session = session.transition_to(SessionState.DECIDED)
    session = session.seal()
    assert session.state is SessionState.RETAINED


def test_review_loop() -> None:
    session = (
        _session().transition_to(SessionState.COLLECTING).transition_to(SessionState.PROCESSING)
    )
    session = session.transition_to(SessionState.PENDING_REVIEW)
    session = session.transition_to(SessionState.IN_REVIEW)
    # El revisor puede devolver el caso a la cola.
    session = session.transition_to(SessionState.PENDING_REVIEW)
    session = session.transition_to(SessionState.IN_REVIEW)
    session = session.transition_to(SessionState.DECIDED)
    assert session.state is SessionState.DECIDED


def test_blocked_is_reversible_and_is_not_deletion() -> None:
    """`BLOCKED` es la limitación del tratamiento del art. 18 GDPR."""
    session = (
        _session()
        .transition_to(SessionState.COLLECTING)
        .transition_to(SessionState.PROCESSING)
        .transition_to(SessionState.DECIDED)
        .seal()
    )
    blocked = session.block()
    assert blocked.state is SessionState.BLOCKED
    assert blocked.transition_to(SessionState.RETAINED).state is SessionState.RETAINED
    assert blocked.artifacts == session.artifacts


# --------------------------------------------------------------------------
# Retención legal: restricción y borrado de la biometría
# --------------------------------------------------------------------------

_NOW = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)


def _retained_with_biometrics() -> OnboardingSession:
    session = _session().with_capture_policy({"DOC_FRONT": {}, "SELFIE": {}}, ())
    session = session.record_upload_key(ArtifactSlot.SELFIE, "sessions/x/SELFIE-1")
    session = session.record_upload_key(ArtifactSlot.DOC_FRONT, "sessions/x/DOC_FRONT-1")
    session = session.bind_liveness_session("live-1", "p")
    session = session.register_artifact(
        Artifact(ArtifactSlot.DOC_FRONT, _ref(), DataClass.DOCUMENT)
    )
    session = session.register_artifact(build_selfie_artifact(_ref()))
    session = session.register_artifact(build_liveness_reference_artifact(_ref()))
    session = session.transition_to(SessionState.PROCESSING)
    return session.transition_to(SessionState.DECIDED).seal()


def test_an_erasure_request_restricts_the_file_and_then_drops_only_biometrics() -> None:
    session = _retained_with_biometrics()

    blocked = session.restrict_for_erasure(_NOW)
    assert blocked.state is SessionState.BLOCKED
    assert blocked.version == session.version + 1
    assert blocked.attributes["erasure_requested_at"] == _NOW.isoformat()
    assert blocked.artifacts == session.artifacts

    minimized = blocked.without_biometrics(_NOW)
    assert minimized.state is SessionState.BLOCKED
    assert minimized.version == blocked.version + 1
    assert [a.slot for a in minimized.artifacts] == [ArtifactSlot.DOC_FRONT]
    assert "liveness" not in minimized.attributes
    assert minimized.attributes["biometrics_erased_at"] == _NOW.isoformat()


def test_only_a_blocked_file_is_minimized_and_only_a_retained_one_is_restricted() -> None:
    session = _retained_with_biometrics()
    with pytest.raises(DomainError):
        session.without_biometrics(_NOW)
    with pytest.raises(InvalidStateTransitionError):
        _session().restrict_for_erasure(_NOW)


def test_the_keys_to_seal_can_be_limited_to_some_slots() -> None:
    session = _retained_with_biometrics()
    biometric = (ArtifactSlot.SELFIE, ArtifactSlot.LIVENESS_VIDEO)
    prefix = f"sessions/{session.session_id.value}"

    assert session.upload_keys_to_seal(biometric) == (f"{prefix}/SELFIE", "sessions/x/SELFIE-1")
    assert set(session.upload_keys_to_seal()) == {
        f"{prefix}/SELFIE",
        f"{prefix}/DOC_FRONT",
        "sessions/x/SELFIE-1",
        "sessions/x/DOC_FRONT-1",
    }


def test_the_end_of_the_relationship_needs_a_date_with_time_zone() -> None:
    session = _session()
    assert session.relationship_ended_at is None
    ended = replace(session, attributes={"relationship_ended_at": _NOW.isoformat()})
    assert ended.relationship_ended_at == _NOW
    for invalid in ("", "ayer", "2026-12-23T10:00:00", 1_700_000_000, True):
        with pytest.raises(ValidationError):
            _ = replace(
                session, attributes={"relationship_ended_at": invalid}
            ).relationship_ended_at


# --------------------------------------------------------------------------
# Invariantes
# --------------------------------------------------------------------------


def test_i2_step_cannot_run_before_dependency() -> None:
    session = _session()
    assert session.can_run("align") is True
    assert session.can_run("ocr") is False
    with pytest.raises(DomainError):
        session.start_step("ocr", ProviderRef("p"))


def test_i2_negative_dependency_satisfies() -> None:
    """`NEGATIVE` es terminal exitoso desde el punto de vista del pipeline."""
    session = _session()
    session = session.start_step("align", ProviderRef("p"))
    session = session.complete_step("align", state=StepState.NEGATIVE)
    assert session.can_run("ocr") is True


def test_i2_failed_dependency_blocks() -> None:
    session = _session()
    session = session.start_step("align", ProviderRef("p"))
    session = session.complete_step("align", state=StepState.FAILED, error_code="OG_PROVIDER")
    assert session.can_run("ocr") is False


def test_i4_terminal_session_rejects_new_artifacts() -> None:
    session = (
        _session()
        .transition_to(SessionState.COLLECTING)
        .transition_to(SessionState.PROCESSING)
        .transition_to(SessionState.DECIDED)
    )
    artifact = Artifact(slot=ArtifactSlot.DOC_FRONT, ref=_ref(), data_class=DataClass.DOCUMENT)
    with pytest.raises(DomainError):
        session.register_artifact(artifact)


def test_i7_biometric_artifact_requires_purge_date() -> None:
    with pytest.raises(ValidationError) as excinfo:
        Artifact(slot=ArtifactSlot.SELFIE, ref=_ref(), data_class=DataClass.BIOMETRIC)
    assert "I7" in excinfo.value.message

    built = build_selfie_artifact(_ref(), purgeable_after_seconds=3600)
    assert built.purgeable_from is not None
    assert built.data_class is DataClass.BIOMETRIC


def test_register_artifact_replaces_same_slot_and_moves_to_collecting() -> None:
    session = _session()
    first = Artifact(
        slot=ArtifactSlot.DOC_FRONT, ref=_ref("tenants/acme/a"), data_class=DataClass.DOCUMENT
    )
    second = Artifact(
        slot=ArtifactSlot.DOC_FRONT, ref=_ref("tenants/acme/b"), data_class=DataClass.DOCUMENT
    )
    session = session.register_artifact(first).register_artifact(second)
    assert len(session.artifacts) == 1
    assert session.artifact(ArtifactSlot.DOC_FRONT) == second
    assert session.state is SessionState.COLLECTING


def test_complete_step_rejects_non_terminal_state() -> None:
    session = _session().start_step("align", ProviderRef("p"))
    with pytest.raises(DomainError):
        session.complete_step("align", state=StepState.RUNNING)


def test_evidence_is_appended_and_step_links_it() -> None:
    evidence = Evidence.create(
        step_id="align",
        kind=EvidenceKind.DOCUMENT_ALIGNMENT,
        provider=ProviderRef("p"),
        verdict=Verdict.PASS,
        scores={"sharpness": 0.9},
    )
    session = _session().start_step("align", ProviderRef("p"))
    session = session.complete_step("align", state=StepState.SUCCEEDED, evidence=evidence)
    assert session.evidences == (evidence,)
    assert session.step("align").evidence_id == evidence.evidence_id
    assert session.step("align").attempts == 1


def test_ready_steps_advances_with_the_graph() -> None:
    session = _session()
    assert [s.step_id for s in session.ready_steps()] == ["align"]
    session = session.start_step("align", ProviderRef("p")).complete_step(
        "align", state=StepState.SUCCEEDED
    )
    assert [s.step_id for s in session.ready_steps()] == ["ocr"]


def test_purge_clears_payload_but_keeps_identity() -> None:
    session = (
        _session()
        .transition_to(SessionState.COLLECTING)
        .transition_to(SessionState.PROCESSING)
        .transition_to(SessionState.DECIDED)
        .seal()
    )
    session = replace(session, external_ref="ext-secreta")
    purged = session.purge()
    assert purged.state is SessionState.PURGED
    assert purged.artifacts == ()
    assert purged.evidences == ()
    assert purged.session_id == session.session_id
    assert purged.tenant_id == session.tenant_id
    assert purged.created_at == session.created_at and purged.expires_at == session.expires_at
    assert purged.subject.value == PURGED_SUBJECT
    assert purged.external_ref is None and purged.steps == ()
    assert set(purged.attributes) == {"purged_at"}
    # El documento que se persiste (códec) no lleva el sujeto original ni la referencia externa.
    from onboarding_generico.adapters.session_codec import session_to_document

    document = json.dumps(session_to_document(purged))
    assert session.subject.value not in document
    assert "ext-secreta" not in document


def test_is_expired() -> None:
    session = _session()
    assert session.is_expired(now=session.created_at) is False
    assert session.is_expired(now=session.created_at + timedelta(seconds=3601)) is True


def test_terminal_states_set_is_consistent_with_transitions() -> None:
    """Ningún estado terminal admite volver a `PROCESSING`."""
    for state in TERMINAL_STATES:
        assert SessionState.PROCESSING not in ALLOWED_TRANSITIONS[state]


def test_liveness_binding_is_immutable_and_single_use() -> None:
    session = _session()
    bound = session.bind_liveness_session("liv-1", "prov")
    assert bound is not session and bound.version == session.version + 1
    assert "liveness" not in session.attributes
    consumed = bound.consume_liveness_session("liv-1")
    assert consumed.attributes["liveness"]["consumed"] is True
    for bad in (None, "", "liv-2"):
        with pytest.raises(ValidationError):
            bound.consume_liveness_session(bad)
    with pytest.raises(ValidationError) as caught:
        consumed.consume_liveness_session("liv-1")
    assert "liv-1" not in caught.value.message
    with pytest.raises(ValidationError):
        session.consume_liveness_session("liv-1")


def test_rebinding_liveness_replaces_the_previous_one() -> None:
    rebound = _session().bind_liveness_session("liv-1", "p").bind_liveness_session("liv-2", "p")
    assert rebound.attributes["liveness"]["provider_session_id"] == "liv-2"
    with pytest.raises(ValidationError):
        rebound.consume_liveness_session("liv-1")


def test_a_used_liveness_blocks_another_one_until_it_is_released() -> None:
    used = _session().bind_liveness_session("liv-1", "p").consume_liveness_session("liv-1")
    with pytest.raises(DomainError):
        used.bind_liveness_session("liv-2", "p")
    # Liberar otra prueba no cambia nada; liberar la usada no la vuelve utilizable.
    assert used.release_liveness_session("liv-otra") is used
    released = used.release_liveness_session("liv-1")
    assert released.version == used.version + 1
    with pytest.raises(ValidationError):
        released.consume_liveness_session("liv-1")
    rebound = released.bind_liveness_session("liv-2", "p")
    assert "released" not in rebound.attributes["liveness"]
    with pytest.raises(DomainError):
        rebound.consume_liveness_session("liv-2").bind_liveness_session("liv-3", "p")


def test_liveness_reference_artifact_is_biometric_with_purge_date() -> None:
    built = build_liveness_reference_artifact(_ref(), purgeable_after_seconds=3600)
    assert built.slot is ArtifactSlot.LIVENESS_REFERENCE
    assert built.data_class is DataClass.BIOMETRIC
    assert built.purgeable_from is not None
    selfie = build_selfie_artifact(_ref(), purgeable_after_seconds=3600, now=built.captured_at)
    assert built.purgeable_from == selfie.purgeable_from


def test_has_open_step_is_false_once_the_step_closes() -> None:
    session = _session()
    assert session.has_open_step(Capability.DOCUMENT_ALIGNMENT) is True
    assert session.has_open_step(Capability.BIOMETRICS_LIVENESS) is False
    session = session.start_step("align", ProviderRef("p"))
    session = session.complete_step("align", state=StepState.NEGATIVE)
    assert session.has_open_step(Capability.DOCUMENT_ALIGNMENT) is False


def test_liveness_attempt_ref_is_a_short_hash_that_hides_the_id() -> None:
    reference = liveness_attempt_ref("sess-secreta-123")
    assert len(reference) == 16 and "secreta" not in reference
    assert reference == liveness_attempt_ref("sess-secreta-123")
    assert reference != liveness_attempt_ref("sess-secreta-124")


def test_a_step_nobody_executes_is_not_reachable() -> None:
    session = _session(
        (
            Step(step_id="align", capability=Capability.DOCUMENT_ALIGNMENT),
            Step(step_id="forgery", capability=Capability.FORGERY_DETECTION),
        )
    )
    assert session.is_reachable("align") is True
    assert session.is_reachable("forgery") is False
    assert session.reachable_required_steps() == ("align",)


def test_a_step_behind_a_dead_end_dependency_is_not_reachable() -> None:
    session = _session()
    session = session.start_step("align", ProviderRef("p")).complete_step(
        "align", state=StepState.FAILED
    )
    assert session.is_reachable("ocr") is False
    assert session.reachable_required_steps() == ()
