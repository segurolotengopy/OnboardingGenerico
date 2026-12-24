"""Pruebas del vencimiento de altas abandonadas y de los rechazos a sesiones vencidas."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.session_codec import session_to_document
from onboarding_generico.application import (
    ExpireStaleSessions,
    ExpireStaleSessionsCommand,
    PurgeCommand,
    PurgeTenantData,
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
    expire_stale_sessions,
)
from onboarding_generico.application.expire_stale_sessions import expire_tenants
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import EventType, SessionState
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.value_objects import SessionId, TenantId, utc_now
from onboarding_generico.errors import (
    AuthorizationError,
    ConcurrencyError,
    DomainError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.observability import configure_logging

PRINCIPAL = "svc-requester"


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


def _start(container: Container) -> str:
    result = StartSession(container).execute(
        StartSessionCommand(
            tenant_id="acme",
            subject_ref="subj-1",
            country="MX",
            document_type="INE_2019",
            principal=PRINCIPAL,
        )
    )
    return result.session_id


def _get(container: Container, tenant: TenantId, session_id: str) -> Any:
    return container.sessions.get(tenant, SessionId(session_id))


def _age(
    container: Container,
    tenant: TenantId,
    session_id: str,
    *,
    state: SessionState | None = None,
    overdue: timedelta = timedelta(seconds=1),
) -> None:
    session = _get(container, tenant, session_id)
    container.sessions.save(
        dataclasses.replace(
            session,
            state=state or session.state,
            expires_at=utc_now() - overdue,
            version=session.version + 1,
        )
    )


def _sweep(container: Container, **overrides: Any) -> Any:
    return ExpireStaleSessions(container).execute(
        ExpireStaleSessionsCommand(tenant_id="acme", principal=PRINCIPAL, **overrides)
    )


@pytest.mark.parametrize(
    "state", [SessionState.CREATED, SessionState.COLLECTING, SessionState.AWAITING_SUBJECT]
)
def test_an_overdue_session_expires_with_its_audit_event(
    container: Container, tenant: TenantId, state: SessionState
) -> None:
    session_id = _start(container)
    _age(container, tenant, session_id, state=state)
    result = _sweep(container)
    assert result.sessions_expired == (session_id,) and result.skipped_changed == ()
    assert result.as_dict()["expired_count"] == 1
    assert _get(container, tenant, session_id).state is SessionState.EXPIRED
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert str(trail[-1].event_type) == "SESSION_STATE_CHANGED"
    assert dict(trail[-1].attributes) == {
        "previous_state": str(state),
        "state": "EXPIRED",
        "reason": "ttl_expired",
    }
    verify_chain(trail)

    again = _sweep(container)
    assert again.sessions_expired == ()
    assert len(container.sessions.audit_trail(tenant, SessionId(session_id))) == len(trail)


@pytest.mark.parametrize(
    "state",
    [
        SessionState.PROCESSING,
        SessionState.PENDING_REVIEW,
        SessionState.IN_REVIEW,
        SessionState.DECIDED,
        SessionState.RETAINED,
        SessionState.BLOCKED,
        SessionState.CANCELLED,
    ],
)
def test_the_sweep_leaves_other_states_alone(
    container: Container, tenant: TenantId, state: SessionState
) -> None:
    session_id = _start(container)
    _age(container, tenant, session_id, state=state)
    assert _sweep(container).sessions_expired == ()
    assert _get(container, tenant, session_id).state is state


def test_the_sweep_ignores_live_sessions_and_honours_the_cap(
    container: Container, tenant: TenantId
) -> None:
    live = _start(container)
    newer, older = _start(container), _start(container)
    _age(container, tenant, newer, overdue=timedelta(minutes=1))
    _age(container, tenant, older, overdue=timedelta(hours=1))
    assert _sweep(container, max_sessions=1).sessions_expired == (older,)
    assert _sweep(container, max_sessions=1).sessions_expired == (newer,)
    assert _get(container, tenant, live).state is SessionState.CREATED


def _stall(
    container: Container,
    tenant: TenantId,
    age: timedelta,
    *,
    moved: bool = False,
    state: SessionState = SessionState.PROCESSING,
) -> str:
    """Sesión sin decisión creada hace `age`; con `moved`, con un evento de auditoría reciente."""
    # `_start` abre siempre en `acme`: la copia es la que se guarda en `tenant`.
    template = _get(container, TenantId("acme"), _start(container))
    # Identificador propio: sin los eventos del alta, el movimiento cuenta desde la creación.
    session_id = uuid4().hex
    container.sessions.save(
        dataclasses.replace(
            template,
            tenant_id=tenant,
            session_id=SessionId(session_id),
            state=state,
            created_at=utc_now() - age,
        )
    )
    if moved:
        identifier = SessionId(session_id)
        chain = AuditChain(
            tenant.value, session_id, container.sessions.audit_trail(tenant, identifier)
        )
        container.sessions.append_audit_event(
            chain.append(
                EventType.SESSION_STATE_CHANGED,
                actor="revisor",
                attributes={},
                occurred_at=utc_now(),
            )
        )
    return session_id


def test_a_stalled_session_behind_a_full_window_still_expires(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    for days in (60, 59, 58):
        _stall(container, tenant, timedelta(days=days), moved=True)
    stalled = _stall(container, tenant, timedelta(days=40))

    assert _sweep(container, max_sessions=2).sessions_expired == (stalled,)


def test_a_tenant_over_the_scan_limit_does_not_stop_the_next_one(
    container: Container,
    tenant: TenantId,
    other_tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 4)
    for name in (tenant, other_tenant):
        container.authorization.grant("svc-gdpr", name, {"tenant:purge"})  # type: ignore[attr-defined]
    crowded = [_stall(container, tenant, timedelta(days=60 - n)) for n in range(6)]
    waiting = _stall(container, other_tenant, timedelta(days=40))

    first, second = expire_tenants(container, (tenant.value, other_tenant.value))

    assert first["sessions_expired"] == crowded[:4] and first["scan_limit_reached"] is True
    assert second["sessions_expired"] == [waiting] and second["scan_limit_reached"] is False


def test_one_state_does_not_use_the_whole_scan_limit(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 4)
    for days in (60, 59, 58, 57, 56):
        _stall(container, tenant, timedelta(days=days), moved=True, state=SessionState.FAILED)
    stalled = _stall(container, tenant, timedelta(days=40))

    result = _sweep(container)

    assert result.sessions_expired == (stalled,) and result.scan_limit_reached


def test_the_cap_covers_overdue_and_stalled_sessions_together(
    container: Container, tenant: TenantId
) -> None:
    older = _stall(container, tenant, timedelta(days=60))
    newer = _stall(container, tenant, timedelta(days=50))
    overdue = _start(container)
    _age(container, tenant, overdue)

    assert _sweep(container, max_sessions=2).sessions_expired == (overdue, older)
    assert _sweep(container, max_sessions=2).sessions_expired == (newer,)


def test_a_session_changed_during_the_sweep_is_skipped_and_the_rest_continue(
    container: Container, tenant: TenantId
) -> None:
    first, second = _start(container), _start(container)
    _age(container, tenant, first, overdue=timedelta(hours=1))
    _age(container, tenant, second)
    real = container.sessions

    class _Changed:
        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            if session.session_id.value == first:
                raise ConcurrencyError("cambió entretanto")
            return real.save_with_audit(session, events, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _Changed())
    try:
        result = _sweep(container)
    finally:
        object.__setattr__(container, "sessions", real)
    assert result.sessions_expired == (second,) and result.skipped_changed == (first,)
    assert _get(container, tenant, first).state is SessionState.CREATED


def test_the_sweep_requires_authorization_and_a_positive_cap(container: Container) -> None:
    with pytest.raises(AuthorizationError):
        ExpireStaleSessions(container).execute(
            ExpireStaleSessionsCommand(tenant_id="acme", principal="intruso")
        )
    with pytest.raises(ValidationError):
        _sweep(container, max_sessions=0)


def test_an_expired_session_can_then_be_purged(container: Container, tenant: TenantId) -> None:
    session_id = _start(container)
    _age(container, tenant, session_id)
    _sweep(container)
    purged = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id="acme", principal=PRINCIPAL, incomplete_older_than_seconds=0)
    )
    assert session_id in purged.sessions_purged


@pytest.mark.parametrize("swept", [False, True])
def test_an_expired_session_rejects_every_step_with_409(
    container: Container, tenant: TenantId, swept: bool
) -> None:
    session_id = _start(container)
    _age(container, tenant, session_id)
    if swept:
        _sweep(container)
    version = _get(container, tenant, session_id).version
    common: dict[str, Any] = {
        "tenant_id": "acme",
        "session_id": session_id,
        "principal": PRINCIPAL,
    }
    attempts = (
        lambda: SubmitDocument(container).execute(
            SubmitDocumentCommand(slot="DOC_FRONT", object_key="x", sha256="0" * 64, **common)
        ),
        lambda: StartLiveness(container).execute(StartLivenessCommand(**common)),
        lambda: SubmitSelfie(container).execute(
            SubmitSelfieCommand(
                object_key="x", sha256="0" * 64, liveness_session_id="liv-1", **common
            )
        ),
        lambda: ResolveDecision(container).execute(ResolveDecisionCommand(**common)),
    )
    for attempt in attempts:
        with pytest.raises(DomainError) as caught:
            attempt()
        assert caught.value.http_status == 409
    stored = _get(container, tenant, session_id)
    assert stored.version == version and stored.artifacts == ()


def _overdue(container: Container, tenant: TenantId, count: int) -> list[str]:
    """Vencidas, de la que venció antes a la que venció después."""
    ids = []
    for n in range(count):
        session_id = _start(container)
        _age(container, tenant, session_id, overdue=timedelta(hours=count - n))
        ids.append(session_id)
    return ids


def test_overdue_sessions_over_the_cap_leave_room_for_a_stalled_one(
    container: Container, tenant: TenantId
) -> None:
    overdue = _overdue(container, tenant, 6)
    stalled = _stall(container, tenant, timedelta(days=40))

    result = _sweep(container, max_sessions=5)

    assert result.sessions_expired == (*overdue[:4], stalled)
    assert result.as_dict()["max_sessions_reached"] is True


def test_without_stalled_sessions_the_overdue_ones_use_the_whole_cap(
    container: Container, tenant: TenantId
) -> None:
    overdue = _overdue(container, tenant, 6)

    assert _sweep(container, max_sessions=5).sessions_expired == tuple(overdue[:5])
    last = _sweep(container, max_sessions=5)
    assert last.sessions_expired == (overdue[5],) and last.max_sessions_reached is False


def test_a_cap_of_one_still_works(container: Container, tenant: TenantId) -> None:
    (overdue,) = _overdue(container, tenant, 1)
    stalled = _stall(container, tenant, timedelta(days=40))

    assert _sweep(container, max_sessions=1).sessions_expired == (overdue,)
    assert _sweep(container, max_sessions=1).sessions_expired == (stalled,)


def test_a_stalled_session_behind_the_scan_limit_expires_in_the_next_run(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 4)
    for days in (60, 59, 58, 57, 56):
        _stall(container, tenant, timedelta(days=days), moved=True)
    stalled = _stall(container, tenant, timedelta(days=40))

    first = _sweep(container)
    second = _sweep(container)

    assert first.sessions_expired == () and first.scan_limit_reached
    assert second.sessions_expired == (stalled,)


def _records(log: io.StringIO, message: str) -> list[dict[str, Any]]:
    records = [json.loads(line) for line in log.getvalue().splitlines()]
    return [r for r in records if r["message"] == message]


def test_the_states_share_the_scan_limit(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 4)
    for state in (SessionState.FAILED, SessionState.IN_REVIEW, SessionState.PENDING_REVIEW):
        _stall(container, tenant, timedelta(days=60), moved=True, state=state)
    _stall(container, tenant, timedelta(days=60), moved=True)
    _stall(container, tenant, timedelta(days=40))

    # A `PROCESSING` le queda una sola lectura: la de la sesión con movimiento reciente.
    result = _sweep(container)

    assert result.sessions_expired == () and result.scan_limit_reached


def test_only_the_states_that_fill_their_share_are_counted(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 4)
    for days in (60, 59):
        _stall(container, tenant, timedelta(days=days), moved=True, state=SessionState.FAILED)

    _sweep(container)

    (warning,) = _records(log, "tope de lectura de trámites trabados alcanzado")
    assert warning["level"] == "WARNING" and warning["fields"]["full_states"] == 1


@pytest.mark.parametrize(("count", "reached"), [(1, False), (2, True)])
def test_reaching_the_session_cap_is_reported(
    container: Container, tenant: TenantId, log: io.StringIO, count: int, reached: bool
) -> None:
    _overdue(container, tenant, count)

    result = _sweep(container, max_sessions=2)

    assert result.max_sessions_reached is reached
    assert result.as_dict()["max_sessions_reached"] is reached
    warnings = _records(log, "tope de sesiones por corrida alcanzado")
    assert [r["level"] for r in warnings] == (["WARNING"] if reached else [])


def test_a_changed_session_also_uses_the_session_cap(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    (session_id,) = _overdue(container, tenant, 1)

    def changed(*args: Any, **kwargs: Any) -> None:
        raise ConcurrencyError("cambió")

    class _Conflicting:
        def __init__(self, real: Any) -> None:
            self.real = real

        def __getattr__(self, name: str) -> Any:
            return changed if name == "save_with_audit" else getattr(self.real, name)

    object.__setattr__(container, "sessions", _Conflicting(container.sessions))

    result = _sweep(container, max_sessions=1)

    assert result.skipped_changed == (session_id,) and result.max_sessions_reached


def _live(container: Container, count: int) -> list[str]:
    """Altas vigentes: ocupan el principio del listado porque se crearon antes."""
    return [_start(container) for _ in range(count)]


def _cursors(container: Container, tenant: TenantId) -> list[Any]:
    return [
        container.idempotency.result_for(tenant, "scan-cursor", f"overdue-{state}")
        for state in ("AWAITING_SUBJECT", "COLLECTING", "CREATED")
    ]


def test_an_overdue_session_behind_live_ones_expires_in_a_later_run(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    _live(container, 4)
    (overdue,) = _overdue(container, tenant, 1)

    runs = [_sweep(container, max_sessions=2) for _ in range(3)]

    assert [r.sessions_expired for r in runs] == [(), (), (overdue,)]
    assert all(r.scan_limit_reached for r in runs)
    warnings = _records(log, "tope de lectura de altas por vencer alcanzado")
    assert len(warnings) == 3 and warnings[0]["level"] == "WARNING"
    assert warnings[0]["fields"] == {
        "tenant": "acme",
        "scan_window": 2,
        "full_states": 1,
    }


def test_the_head_is_read_in_every_run_wherever_the_cursor_is(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    first, *_ = _live(container, 6)
    _sweep(container, max_sessions=2)
    _sweep(container, max_sessions=2)

    for _ in range(3):
        _age(container, tenant, first, state=SessionState.CREATED)
        assert _sweep(container, max_sessions=2).sessions_expired == (first,)
        session = _get(container, tenant, first)
        container.sessions.save(
            dataclasses.replace(
                session,
                state=SessionState.CREATED,
                expires_at=utc_now() + timedelta(hours=1),
                version=session.version + 1,
            )
        )


def test_below_the_window_no_cursor_is_saved_and_nothing_is_reported(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 3)
    _live(container, 2)

    result = _sweep(container, max_sessions=2)

    assert result.scan_limit_reached is False
    assert _cursors(container, tenant) == [None, None, None]
    assert _records(log, "tope de lectura de altas por vencer alcanzado") == []


def test_the_window_is_never_smaller_than_the_session_cap(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 1)
    _live(container, 2)
    (overdue,) = _overdue(container, tenant, 1)

    result = _sweep(container, max_sessions=3)

    assert result.sessions_expired == (overdue,)
    (warning,) = _records(log, "tope de lectura de altas por vencer alcanzado")
    assert warning["fields"]["scan_window"] == 3


def test_only_the_states_that_fill_the_rotating_window_are_counted(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    for session_id in _live(container, 3):
        session = _get(container, tenant, session_id)
        container.sessions.save(
            dataclasses.replace(session, state=SessionState.COLLECTING, version=session.version + 1)
        )
    leaving, _ = _live(container, 2)
    real = container.sessions

    class _Shrinking:
        """Una alta deja `CREATED` justo después de que se leyó su cabeza."""

        def list_by_state(self, tenant_id: Any, state: SessionState, **kwargs: Any) -> Any:
            page = real.list_by_state(tenant_id, state, **kwargs)
            current = _get(container, tenant, leaving)
            if state is SessionState.CREATED and current.state is SessionState.CREATED:
                real.save(
                    dataclasses.replace(
                        current, state=SessionState.CANCELLED, version=current.version + 1
                    )
                )
            return page

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _Shrinking())
    try:
        _sweep(container, max_sessions=2)
    finally:
        object.__setattr__(container, "sessions", real)

    (warning,) = _records(log, "tope de lectura de altas por vencer alcanzado")
    assert warning["fields"]["full_states"] == 1


def test_an_overdue_session_seen_twice_is_tried_once(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    ids = _overdue(container, tenant, 3)

    # La cabeza y la primera ventana del cursor son las mismas dos sesiones.
    result = _sweep(container, max_sessions=2)

    assert result.sessions_expired == tuple(ids[:2])
    assert result.skipped_changed == ()


def test_the_oldest_overdue_wins_over_the_head(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    newer = _start(container)
    _live(container, 3)
    older = _start(container)
    _age(container, tenant, older, overdue=timedelta(hours=2))
    _sweep(container, max_sessions=2)
    _sweep(container, max_sessions=2)
    _age(container, tenant, newer)

    assert _sweep(container, max_sessions=1).sessions_expired == (older,)


def _stall_many(
    container: Container, tenant: TenantId, count: int, state: SessionState
) -> list[str]:
    """Trabadas de un estado, de la más antigua a la más nueva."""
    return [_stall(container, tenant, timedelta(days=60 - n), state=state) for n in range(count)]


def test_one_stalled_state_does_not_use_the_whole_session_cap(
    container: Container, tenant: TenantId
) -> None:
    failed = _stall_many(container, tenant, 6, SessionState.FAILED)
    (processing,) = _stall_many(container, tenant, 1, SessionState.PROCESSING)

    result = _sweep(container, max_sessions=4)

    assert processing in result.sessions_expired
    assert result.sessions_expired == (failed[0], processing, *failed[1:3])


def test_every_stalled_state_gets_its_share_of_the_session_cap(
    container: Container, tenant: TenantId
) -> None:
    states = sorted(expire_stale_sessions.STALLED_STATES)
    ids = [_stall_many(container, tenant, 3, state) for state in states]

    result = _sweep(container, max_sessions=4)

    assert result.sessions_expired == tuple(batch[0] for batch in ids)


def test_a_single_stalled_state_uses_the_whole_session_cap(
    container: Container, tenant: TenantId
) -> None:
    failed = _stall_many(container, tenant, 6, SessionState.FAILED)

    result = _sweep(container, max_sessions=5)

    assert result.sessions_expired == tuple(failed[:5])
    assert result.max_sessions_reached and not result.scan_limit_reached


def test_the_second_round_stays_within_the_scan_limit(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 8)
    failed = _stall_many(container, tenant, 12, SessionState.FAILED)

    result = _sweep(container, max_sessions=10)

    # Primera vuelta: 2 (la parte del cupo de FAILED). Segunda: las 6 lecturas que quedan.
    assert result.sessions_expired == tuple(failed[:8])
    assert result.scan_limit_reached


def test_a_stalled_session_changed_meanwhile_is_not_retried_in_the_second_round(
    container: Container, tenant: TenantId
) -> None:
    failed = _stall_many(container, tenant, 3, SessionState.FAILED)
    real = container.sessions
    attempts: list[str] = []

    class _Changed:
        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            attempts.append(session.session_id.value)
            if session.session_id.value == failed[0]:
                raise ConcurrencyError("cambió entretanto")
            return real.save_with_audit(session, events, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _Changed())
    try:
        result = _sweep(container, max_sessions=4)
    finally:
        object.__setattr__(container, "sessions", real)

    assert attempts == failed
    assert result.skipped_changed == (failed[0],)
    assert result.sessions_expired == tuple(failed[1:])


class _Unreadable:
    """Repositorio que no puede decodificar una página que incluya la sesión `bad`."""

    def __init__(self, real: Any, bad: str, error: Exception) -> None:
        self.real, self.bad, self.error = real, bad, error

    def list_by_state(self, tenant_id: Any, state: SessionState, **kwargs: Any) -> Any:
        page = self.real.list_by_state(tenant_id, state, **kwargs)
        if any(s.session_id.value == self.bad for s in page):
            raise self.error
        return page

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


def _collecting(container: Container, tenant: TenantId, count: int) -> list[str]:
    ids = _live(container, count)
    for session_id in ids:
        _age(container, tenant, session_id, state=SessionState.COLLECTING, overdue=-timedelta(1))
    return ids


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ValidationError("contenido-ilegible"), "OG_VALIDATION"),
        (ValueError("contenido-ilegible"), "ValueError"),
    ],
)
def test_an_unreadable_record_behind_the_head_does_not_stop_the_sweep(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
    error: Exception,
    code: str,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    *_, bad = _collecting(container, tenant, 3)
    real = container.sessions
    object.__setattr__(container, "sessions", _Unreadable(real, bad, error))
    try:
        for _ in range(3):
            (overdue,) = _overdue(container, tenant, 1)
            result = _sweep(container, max_sessions=2)
            assert result.sessions_expired == (overdue,) and result.scan_limit_reached
    finally:
        object.__setattr__(container, "sessions", real)

    warnings = _records(log, "registro ilegible en la rotación de altas por vencer")
    assert len(warnings) == 2 and warnings[0]["level"] == "WARNING"
    assert warnings[0]["fields"] == {"tenant": "acme", "code": code}
    assert bad not in log.getvalue() and "contenido-ilegible" not in log.getvalue()


@pytest.mark.parametrize(
    ("position", "error"),
    [
        (0, ValidationError("ilegible")),
        (0, ValueError("ilegible")),
        (2, TenantIsolationError("de otro comercio")),
        (2, RuntimeError("almacén caído")),
    ],
)
def test_the_head_and_isolation_errors_still_fail_the_sweep(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    position: int,
    error: Exception,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    bad = _collecting(container, tenant, 3)[position]
    real = container.sessions
    object.__setattr__(container, "sessions", _Unreadable(real, bad, error))
    try:
        with pytest.raises(type(error)):
            for _ in range(3):
                _sweep(container, max_sessions=2)
    finally:
        object.__setattr__(container, "sessions", real)


def test_a_cap_below_the_number_of_states_still_expires_stalled_sessions(
    container: Container, tenant: TenantId
) -> None:
    states = sorted(expire_stale_sessions.STALLED_STATES)
    ids = [_stall_many(container, tenant, 2, state) for state in states]

    result = _sweep(container, max_sessions=2)

    assert result.sessions_expired == (ids[0][0], ids[1][0])


def test_a_state_that_used_up_its_reads_does_not_enter_the_second_round(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "STALLED_SCAN_LIMIT", 8)
    for days in (60, 59):
        _stall(container, tenant, timedelta(days=days), moved=True, state=SessionState.FAILED)
    _stall(container, tenant, timedelta(days=40), state=SessionState.FAILED)

    result = _sweep(container)

    assert result.sessions_expired == () and result.scan_limit_reached
    (warning,) = _records(log, "tope de lectura de trámites trabados alcanzado")
    assert warning["fields"]["full_states"] == 1


def test_a_value_error_from_the_cursor_store_still_fails_the_sweep(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    _live(container, 3)
    real = container.idempotency

    class _Broken:
        def result_for(self, tenant_id: Any, scope: str, key: str) -> Any:
            if key.startswith("overdue-"):
                raise ValueError("cursor")
            return real.result_for(tenant_id, scope, key)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "idempotency", _Broken())
    try:
        with pytest.raises(ValueError, match="cursor"):
            _sweep(container, max_sessions=2)
    finally:
        object.__setattr__(container, "idempotency", real)


def _aggregate(**changes: Any) -> Any:
    """Ítem de DynamoDB cuyo agregado es el de la sesión con `changes` aplicados."""
    return lambda doc: {"aggregate": json.dumps({**doc, **changes})}


@pytest.mark.parametrize(
    ("item", "code"),
    [
        (_aggregate(schema=99), "OG_VALIDATION"),
        (_aggregate(state="DESCONOCIDO"), "ValueError"),
        (_aggregate(created_at="ayer"), "ValueError"),
        (lambda doc: {"aggregate": "{"}, "JSONDecodeError"),
        (_aggregate(steps=None), "TypeError"),
        (_aggregate(spec_ref=None), "TypeError"),
        (_aggregate(version=None), "TypeError"),
        (_aggregate(subject=None), "TypeError"),
        (lambda doc: {"aggregate": "[]"}, "AttributeError"),
        (lambda doc: {}, "KeyError"),
        (_aggregate(version=float("inf")), "OverflowError"),
        # Según la versión del intérprete, el anidamiento excesivo da uno u otro error.
        (lambda doc: {"aggregate": "[" * 100_000}, "RecursionError|JSONDecodeError"),
    ],
)
def test_a_corrupt_document_behind_the_head_does_not_stop_the_sweep(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
    item: Any,
    code: str,
) -> None:
    monkeypatch.setattr(expire_stale_sessions, "SCAN_WINDOW", 2)
    *_, bad = _collecting(container, tenant, 3)
    stored = item(session_to_document(_get(container, tenant, bad)))

    class _Table:
        def get_item(self, **kwargs: Any) -> dict[str, Any]:
            # Un ítem sin `aggregate` sigue siendo un ítem.
            return {"Item": {"SK": f"SESSION#{bad}", **stored}}

    dynamodb = SimpleNamespace(Table=lambda name: _Table())
    monkeypatch.setattr(persistence, "resource", lambda service, region: dynamodb)
    dynamo = persistence.DynamoDbSessionRepository(Settings())
    real = container.sessions

    class _Corrupt:
        """Lee la sesión `bad` con el adaptador de DynamoDB y el códec reales."""

        def list_by_state(self, tenant_id: Any, state: SessionState, **kwargs: Any) -> Any:
            page = real.list_by_state(tenant_id, state, **kwargs)
            if any(s.session_id.value == bad for s in page):
                dynamo.find(tenant_id, SessionId(bad))
            return page

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    object.__setattr__(container, "sessions", _Corrupt())
    try:
        for _ in range(3):
            (overdue,) = _overdue(container, tenant, 1)
            result = _sweep(container, max_sessions=2)
            assert result.sessions_expired == (overdue,) and result.scan_limit_reached
    finally:
        object.__setattr__(container, "sessions", real)

    warnings = _records(log, "registro ilegible en la rotación de altas por vencer")
    assert [r["fields"]["tenant"] for r in warnings] == ["acme"] * 2
    assert all(set(r["fields"]) == {"tenant", "code"} for r in warnings)
    assert all(r["fields"]["code"] in code.split("|") for r in warnings)
