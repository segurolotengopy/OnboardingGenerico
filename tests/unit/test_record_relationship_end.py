"""Aviso de fin de relación: la tabla de casos, el aislamiento y la auditoría."""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_erasure import _approved, _purge
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.application.record_relationship_end import (
    RecordRelationshipEnd,
    RecordRelationshipEndCommand,
    RecordRelationshipEndResult,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import DocumentType, EventType, SessionState
from onboarding_generico.domain.events import verify_chain
from onboarding_generico.domain.retention import RetentionPolicy
from onboarding_generico.domain.session import OnboardingSession
from onboarding_generico.domain.value_objects import FlowSpecRef, SessionId, SubjectRef, TenantId
from onboarding_generico.errors import (
    AuthorizationError,
    ConcurrencyError,
    DomainError,
    SubjectNotFoundError,
    ValidationError,
)
from onboarding_generico.observability import configure_logging

SUBJECT = "titular-centinela-7788"
CREATED = datetime(2025, 1, 10, 12, 0, tzinfo=UTC)
ENDED = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _grant(container: Container, tenant: TenantId) -> None:
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]


def _add(
    container: Container,
    tenant_id: TenantId,
    number: int,
    state: SessionState = SessionState.RETAINED,
    subject: str = SUBJECT,
) -> SessionId:
    session_id = SessionId(f"{number:032x}")
    container.sessions.save(
        OnboardingSession(
            session_id=session_id,
            tenant_id=tenant_id,
            subject=SubjectRef(subject),
            country="MX",
            document_type=DocumentType.INE_2019,
            tier="standard",
            spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
            state=state,
            version=1,
            created_at=CREATED + timedelta(minutes=number),
        )
    )
    return session_id


def _notify(
    container: Container, tenant_id: TenantId, ended_at: Any = None, **changes: Any
) -> RecordRelationshipEndResult:
    command = RecordRelationshipEndCommand(
        tenant_id=tenant_id.value,
        subject_ref=SUBJECT,
        ended_at=ENDED.isoformat() if ended_at is None else ended_at,
        principal=PRINCIPAL,
    )
    return RecordRelationshipEnd(container).execute(replace(command, **changes))


def _snapshot(container: Container, tenant_id: TenantId, *ids: SessionId) -> list[Any]:
    return [
        (
            container.sessions.get(tenant_id, i),
            container.sessions.audit_trail(tenant_id, i),
        )
        for i in ids
    ]


def test_every_decided_file_is_marked_and_audited(container: Container, tenant: TenantId) -> None:
    decided = [
        _add(container, tenant, n, state)
        for n, state in enumerate(
            (SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED), start=1
        )
    ]

    result = _notify(container, tenant, "2026-03-01T08:00:00-04:00")

    assert result.as_dict() == {
        "updated": [i.value for i in decided],
        "unchanged": [],
        "undecided": [],
        "later_relationship": [],
        "unreadable": [],
    }
    for session, trail in _snapshot(container, tenant, *decided):
        assert session.version == 2
        assert session.relationship_ended_at == ENDED
        verify_chain(trail)
        (event,) = trail
        assert event.event_type is EventType.RELATIONSHIP_ENDED
        assert event.actor == PRINCIPAL
        assert event.attributes == {
            "relationship_ended_at": ENDED.isoformat(),
            "previous_relationship_ended_at": None,
        }
        assert SUBJECT not in str(event.as_dict())


@pytest.mark.parametrize(
    "ended_at",
    [
        (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        "2026-03-01T12:00:00",
        "2026-03-01",
        "ayer",
        "0001-01-01T00:00:00+01:00",
        20260301,
    ],
)
def test_a_future_or_malformed_date_is_rejected(
    container: Container, tenant: TenantId, ended_at: Any
) -> None:
    session_id = _add(container, tenant, 1)
    before = _snapshot(container, tenant, session_id)

    with pytest.raises(ValidationError) as caught:
        _notify(container, tenant, ended_at)

    assert caught.value.http_status == 400
    assert _snapshot(container, tenant, session_id) == before


@pytest.mark.parametrize("subject_ref", ["", "x" * 129, None])
def test_an_invalid_subject_is_rejected(
    container: Container, tenant: TenantId, subject_ref: Any
) -> None:
    with pytest.raises(ValidationError):
        _notify(container, tenant, subject_ref=subject_ref)


def test_a_notice_older_than_every_session_touches_none(
    container: Container, tenant: TenantId
) -> None:
    ids = [
        _add(container, tenant, 1),
        _add(container, tenant, 2, SessionState.CREATED),
        _add(container, tenant, 3, SessionState.BLOCKED),
    ]
    before = _snapshot(container, tenant, *ids)

    result = _notify(container, tenant, (CREATED - timedelta(days=400)).isoformat())

    assert result.later_relationship == tuple(i.value for i in ids)
    assert result.updated == result.unchanged == result.undecided == ()
    assert _snapshot(container, tenant, *ids) == before


def test_the_creation_instant_belongs_to_the_ended_relationship(
    container: Container, tenant: TenantId
) -> None:
    reached = _add(container, tenant, 1)
    later = _add(container, tenant, 2)
    ended = (CREATED + timedelta(minutes=1)).isoformat()

    result = _notify(container, tenant, ended)

    assert (result.updated, result.later_relationship) == ((reached.value,), (later.value,))


def test_a_later_file_with_a_newer_date_does_not_block_an_old_notice(
    container: Container, tenant: TenantId
) -> None:
    old = _add(container, tenant, 1)
    new = _add(container, tenant, 2)
    current = container.sessions.get(tenant, new)
    container.sessions.save(current.with_relationship_end(ENDED))
    before = _snapshot(container, tenant, new)

    result = _notify(container, tenant, (CREATED + timedelta(minutes=1)).isoformat())

    assert (result.updated, result.later_relationship) == ((old.value,), (new.value,))
    assert _snapshot(container, tenant, new) == before


def test_the_same_date_writes_and_audits_nothing(container: Container, tenant: TenantId) -> None:
    session_id = _add(container, tenant, 1)
    _notify(container, tenant)
    before = _snapshot(container, tenant, session_id)

    result = _notify(container, tenant, "2026-03-01T08:00:00-04:00")

    assert (result.updated, result.unchanged) == ((), (session_id.value,))
    assert _snapshot(container, tenant, session_id) == before


def test_a_later_date_updates_and_audits_the_previous_one(
    container: Container, tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    _notify(container, tenant)
    later = ENDED + timedelta(days=30)

    assert _notify(container, tenant, later.isoformat()).updated == (session_id.value,)

    ((session, trail),) = _snapshot(container, tenant, session_id)
    assert session.relationship_ended_at == later
    verify_chain(trail)
    assert trail[-1].attributes == {
        "relationship_ended_at": later.isoformat(),
        "previous_relationship_ended_at": ENDED.isoformat(),
    }


def test_an_earlier_date_than_the_recorded_one_changes_nothing(
    container: Container, tenant: TenantId
) -> None:
    # El primero no tiene fecha: se escribiría antes de llegar al que provoca el 409.
    first = _add(container, tenant, 1)
    second = _add(container, tenant, 2)
    session = container.sessions.get(tenant, second)
    container.sessions.save(session.with_relationship_end(ENDED))
    before = _snapshot(container, tenant, first, second)

    with pytest.raises(DomainError) as caught:
        _notify(container, tenant, (ENDED - timedelta(seconds=1)).isoformat())

    assert caught.value.http_status == 409
    assert SUBJECT not in str(caught.value.to_dict())
    assert _snapshot(container, tenant, first, second) == before


@pytest.mark.parametrize("purged_only", [False, True])
def test_a_subject_without_files_is_not_found(
    container: Container, tenant: TenantId, purged_only: bool
) -> None:
    if purged_only:
        _add(container, tenant, 1, SessionState.PURGED)

    with pytest.raises(SubjectNotFoundError) as caught:
        _notify(container, tenant)

    assert SUBJECT not in str(caught.value.to_dict())


def test_undecided_sessions_are_listed_and_left_alone(
    container: Container, tenant: TenantId
) -> None:
    states = sorted(
        set(SessionState)
        - {SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED, SessionState.PURGED}
    )
    ids = [_add(container, tenant, n, state) for n, state in enumerate(states, start=1)]
    purged = _add(container, tenant, 99, SessionState.PURGED)
    before = _snapshot(container, tenant, *ids, purged)

    result = _notify(container, tenant)

    assert result.undecided == tuple(i.value for i in ids)
    assert result.updated == result.unchanged == ()
    assert _snapshot(container, tenant, *ids, purged) == before


def test_a_partial_conflict_is_completed_by_repeating(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _add(container, tenant, 1)
    second = _add(container, tenant, 2)
    repository = type(container.sessions)
    save = repository.save_with_audit

    def _conflict(self: Any, session: OnboardingSession, *args: Any, **kwargs: Any) -> Any:
        if session.session_id == second:
            raise ConcurrencyError("otro escritor avanzó la versión")
        return save(self, session, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repository, "save_with_audit", _conflict)
        with pytest.raises(ConcurrencyError) as caught:
            _notify(container, tenant)
    assert (caught.value.code, caught.value.http_status) == ("OG_CONCURRENCY", 409)

    result = _notify(container, tenant)

    assert (result.updated, result.unchanged) == ((second.value,), (first.value,))
    for session, trail in _snapshot(container, tenant, first, second):
        assert session.relationship_ended_at == ENDED
        assert len(trail) == 1


def _damage(container: Container, tenant_id: TenantId, session_id: SessionId) -> None:
    session = container.sessions.get(tenant_id, session_id)
    container.sessions.save(
        replace(session, attributes={"relationship_ended_at": "fecha-rota"})
    )


def test_an_unreadable_date_does_not_block_the_notice(
    container: Container, tenant: TenantId, log: io.StringIO
) -> None:
    damaged = _add(container, tenant, 1)
    healthy = _add(container, tenant, 2)
    _damage(container, tenant, damaged)
    before = _snapshot(container, tenant, damaged)

    result = _notify(container, tenant)

    assert (result.updated, result.unreadable) == ((healthy.value,), (damaged.value,))
    assert _snapshot(container, tenant, damaged) == before
    assert container.sessions.get(tenant, healthy).relationship_ended_at == ENDED
    assert "ilegible" in log.getvalue() and "fecha-rota" not in log.getvalue()


def test_only_unreadable_dates_update_nothing(container: Container, tenant: TenantId) -> None:
    damaged = _add(container, tenant, 1)
    _damage(container, tenant, damaged)
    before = _snapshot(container, tenant, damaged)

    result = _notify(container, tenant)

    assert result.updated == () and result.unreadable == (damaged.value,)
    assert _snapshot(container, tenant, damaged) == before


def test_a_conflict_still_writes_nothing_beside_an_unreadable_date(
    container: Container, tenant: TenantId
) -> None:
    damaged = _add(container, tenant, 1)
    pending = _add(container, tenant, 2)
    later = _add(container, tenant, 3)
    _damage(container, tenant, damaged)
    session = container.sessions.get(tenant, later)
    container.sessions.save(session.with_relationship_end(ENDED + timedelta(days=1)))
    before = _snapshot(container, tenant, damaged, pending, later)

    with pytest.raises(DomainError):
        _notify(container, tenant)

    assert _snapshot(container, tenant, damaged, pending, later) == before


def test_a_principal_without_the_action_is_denied(container: Container, tenant: TenantId) -> None:
    session_id = _add(container, tenant, 1)
    container.authorization.grant("otro", tenant, {"session:create"})  # type: ignore[attr-defined]
    before = _snapshot(container, tenant, session_id)

    with pytest.raises(AuthorizationError):
        _notify(container, tenant, principal="otro")

    assert _snapshot(container, tenant, session_id) == before


def test_another_tenant_with_the_same_subject_is_neither_listed_nor_touched(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    mine = _add(container, tenant, 1)
    theirs = _add(container, other_tenant, 2)
    before = _snapshot(container, other_tenant, theirs)

    result = _notify(container, tenant)

    assert result.updated == (mine.value,)
    assert result.unchanged == result.undecided == ()
    assert _snapshot(container, other_tenant, theirs) == before


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


def test_the_subject_never_reaches_the_log(
    container: Container, tenant: TenantId, log: io.StringIO
) -> None:
    _add(container, tenant, 1)

    _notify(container, tenant)
    with pytest.raises(DomainError):
        _notify(container, tenant, (ENDED - timedelta(days=1)).isoformat())

    assert "fin de relación registrado" in log.getvalue()
    assert SUBJECT not in log.getvalue()


def test_the_notice_is_what_starts_the_retention_clock(
    container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]
) -> None:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    client = _Client(container, tenant)
    client.document("DOC_FRONT")
    _approved(client)
    (held,) = _purge(client, sweep=True).retained
    assert held["purgeable_from"] is None

    ended = datetime.now(UTC)
    result = _notify(container, tenant, ended.isoformat(), subject_ref="subj-1")

    assert result.updated == (client.session_id,)
    session = client.session()
    policy = RetentionPolicy.from_config(container.config.get_tenant_config(tenant))
    deadline = policy.purgeable_from(session.created_at, ended)
    assert deadline is not None and deadline > ended
    (held,) = _purge(client, sweep=True).retained
    assert held["purgeable_from"] == deadline.isoformat()
    verify_chain(container.sessions.audit_trail(tenant, SessionId(client.session_id)))
