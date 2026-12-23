"""Pruebas del códec compartido de sesión y evento de auditoría."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from onboarding_generico.adapters.session_codec import (
    audit_event_from_document,
    audit_event_to_document,
    session_from_document,
    session_to_document,
)
from onboarding_generico.domain.enums import (
    Capability,
    DocumentType,
    EventType,
    EvidenceKind,
    StepState,
    Verdict,
)
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import (
    OnboardingSession,
    Step,
    build_selfie_artifact,
)
from onboarding_generico.domain.value_objects import (
    Evidence,
    FlowSpecRef,
    ObjectRef,
    ProviderRef,
    SubjectRef,
    TenantId,
)
from onboarding_generico.errors import (
    AuditSequenceConflictError,
    ConcurrencyError,
    TenantIsolationError,
    ValidationError,
)

TENANT = TenantId("acme")
PROVIDER = ProviderRef("rekognition", "2026-01")


def _session() -> OnboardingSession:
    steps = (
        Step(step_id="liveness", capability=Capability.BIOMETRICS_LIVENESS),
        Step(
            step_id="match",
            capability=Capability.BIOMETRICS_FACEMATCH,
            depends_on=("liveness",),
            required=False,
        ),
    )
    session = OnboardingSession.start(
        tenant_id=TENANT,
        subject=SubjectRef("sujeto-1"),
        country="BO",
        document_type=next(iter(DocumentType)),
        tier="IAL2",
        spec_ref=FlowSpecRef(key="k", version="3", content_hash="sha256:" + "a" * 64),
        steps=steps,
        ttl_seconds=3600,
        external_ref="ext-1",
    )
    ref = ObjectRef.build(scheme="mem", bucket="b", key="k/selfie", sha256="c" * 64, size_bytes=7)
    session = session.register_artifact(build_selfie_artifact(ref))
    evidence = Evidence.create(
        step_id="liveness",
        kind=next(iter(EvidenceKind)),
        provider=PROVIDER,
        verdict=next(iter(Verdict)),
        scores={"liveness": 1.0, "quality": 0.1 + 0.2},
        thresholds={"liveness": 0.9},
    )
    session = session.start_step("liveness", PROVIDER)
    return session.complete_step("liveness", state=StepState.SUCCEEDED, evidence=evidence)


def _roundtrip(session: OnboardingSession) -> OnboardingSession:
    doc = json.loads(json.dumps(session_to_document(session)))
    return session_from_document(doc, tenant_id=TENANT)


def test_full_session_roundtrips() -> None:
    session = _session()
    assert session_to_document(session)["schema"] == 1
    assert _roundtrip(session) == session


@pytest.mark.parametrize("stage", ["bound", "consumed", "released"])
def test_liveness_binding_states_roundtrip(stage: str) -> None:
    session = _session().bind_liveness_session("prov-sess", "rekognition")
    if stage in {"consumed", "released"}:
        session = session.consume_liveness_session("prov-sess")
    if stage == "released":
        session = session.release_liveness_session("prov-sess")
    restored = _roundtrip(session)
    assert restored == session
    assert restored.attributes["liveness"] == session.attributes["liveness"]
    assert restored.attributes["liveness"]["consumed"] is (stage != "bound")
    assert restored.evidences[0].scores["liveness"] == 1.0
    assert isinstance(restored.evidences[0].scores["liveness"], float)


def test_dates_are_utc_iso_and_naive_dates_are_rejected() -> None:
    local = timezone(timedelta(hours=-4))
    session = replace(_session(), created_at=datetime(2026, 1, 1, 8, 0, tzinfo=local))
    doc = session_to_document(session)
    assert doc["created_at"] == "2026-01-01T12:00:00+00:00"
    assert _roundtrip(session) == session
    with pytest.raises(ValidationError):
        session_to_document(replace(session, created_at=datetime(2026, 1, 1, 8, 0)))


def test_foreign_tenant_is_rejected() -> None:
    doc = session_to_document(_session())
    with pytest.raises(TenantIsolationError):
        session_from_document(doc, tenant_id=TenantId("otro"))


def test_unknown_schema_is_rejected() -> None:
    doc: dict[str, Any] = session_to_document(_session())
    doc["schema"] = 2
    with pytest.raises(ValidationError):
        session_from_document(doc, tenant_id=TENANT)
    event_doc = audit_event_to_document(
        AuditChain("acme", "a" * 32).append(EventType.SESSION_CREATED, actor="x")
    )
    event_doc["schema"] = 99
    with pytest.raises(ValidationError):
        audit_event_from_document(event_doc)


def test_unserializable_attribute_is_rejected() -> None:
    session = _session()
    with pytest.raises(ValidationError):
        session_to_document(replace(session, attributes={"x": object()}))


def test_audit_chain_roundtrips_intact() -> None:
    chain = AuditChain("acme", "a" * 32)
    local = timezone(timedelta(hours=-4))
    chain.append(
        EventType.SESSION_CREATED,
        actor="w",
        attributes={"score": 1.0, "ñ": "área", "nested": {"a": [1, 2.5, None]}},
        occurred_at=datetime(2026, 5, 1, 12, 0, 0, 123456, tzinfo=local),
    )
    chain.append(EventType.STEP_STARTED, actor="w", attributes={"threshold": 0.50})
    docs = [json.loads(json.dumps(audit_event_to_document(e))) for e in chain.events]
    assert isinstance(docs[0]["attributes_json"], str)
    restored = [audit_event_from_document(d) for d in docs]
    assert restored == list(chain.events)
    assert all(isinstance(e.attributes.get("score", 0.0), float) for e in restored)
    assert all(e.is_intact() for e in restored)
    verify_chain(restored)


def test_audit_sequence_conflict_error() -> None:
    error = AuditSequenceConflictError("conflicto")
    assert isinstance(error, ConcurrencyError)
    assert error.code == "OG_AUDIT_SEQUENCE_CONFLICT"


@pytest.mark.parametrize("field", ["subject", "spec_ref", "steps", "created_at", "attributes"])
def test_session_document_missing_field_is_a_validation_error(field: str) -> None:
    doc = session_to_document(_session())
    del doc[field]
    with pytest.raises(ValidationError) as info:
        session_from_document(doc, tenant_id=TENANT)
    assert info.value.details["field"] == field
    assert "sujeto-1" not in str(info.value.to_dict())


def test_nested_missing_field_is_named() -> None:
    doc = session_to_document(_session())
    del doc["steps"][0]["capability"]
    with pytest.raises(ValidationError) as info:
        session_from_document(doc, tenant_id=TENANT)
    assert info.value.details["field"] == "capability"


@pytest.mark.parametrize("field", ["event_id", "attributes_json", "occurred_at", "event_hash"])
def test_audit_document_missing_field_is_a_validation_error(field: str) -> None:
    event = AuditChain("acme", "a" * 32).append(
        event_type=next(iter(EventType)), actor="sistema", attributes={"n": 1}
    )
    doc = audit_event_to_document(event)
    del doc[field]
    with pytest.raises(ValidationError) as info:
        audit_event_from_document(doc)
    assert info.value.details["field"] == field
