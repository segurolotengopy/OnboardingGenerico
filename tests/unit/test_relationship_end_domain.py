"""Fin de la relación en el agregado, acción nueva y error del titular."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from onboarding_generico.domain import tenancy
from onboarding_generico.domain.enums import DocumentType, EventType, SessionState
from onboarding_generico.domain.session import OnboardingSession
from onboarding_generico.domain.value_objects import FlowSpecRef, SessionId, SubjectRef, TenantId
from onboarding_generico.errors import DomainError, SubjectNotFoundError, ValidationError

_ENDED = datetime(2026, 3, 1, 8, 0, tzinfo=timezone(timedelta(hours=-4)))
_DECIDED = {SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED}


def _session(state: SessionState) -> OnboardingSession:
    return OnboardingSession(
        session_id=SessionId("a" * 32),
        tenant_id=TenantId("acme"),
        subject=SubjectRef("titular-1"),
        country="MX",
        document_type=DocumentType.INE_2019,
        tier="standard",
        spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
        state=state,
        version=3,
        attributes={"otro": 1},
    )


@pytest.mark.parametrize("state", sorted(_DECIDED))
def test_a_decided_file_records_the_end_in_utc_and_advances_the_version(
    state: SessionState,
) -> None:
    session = _session(state)

    updated = session.with_relationship_end(_ENDED)

    assert updated.relationship_ended_at == _ENDED.astimezone(UTC)
    assert updated.attributes == {
        "otro": 1,
        "relationship_ended_at": "2026-03-01T12:00:00+00:00",
    }
    assert updated == replace(session, attributes=updated.attributes, version=4)


@pytest.mark.parametrize("state", sorted(set(SessionState) - _DECIDED))
def test_a_file_without_decision_admits_no_end(state: SessionState) -> None:
    with pytest.raises(DomainError):
        _session(state).with_relationship_end(_ENDED)


def test_a_date_without_zone_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _session(SessionState.RETAINED).with_relationship_end(_ENDED.replace(tzinfo=None))


def test_the_new_action_belongs_to_the_requester_only() -> None:
    assert "subjects:lifecycle" in tenancy.TENANT_ACTIONS
    assert "subjects:lifecycle" in tenancy.REQUESTER_ACTIONS
    assert "subjects:lifecycle" not in tenancy.REVIEWER_ACTIONS | tenancy.PURGE_ACTIONS


def test_the_contract_values_are_stable() -> None:
    assert EventType.RELATIONSHIP_ENDED.value == "RELATIONSHIP_ENDED"
    error = SubjectNotFoundError("sin expedientes")
    assert (error.code, error.http_status) == ("OG_SUBJECT_NOT_FOUND", 404)
