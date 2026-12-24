"""Vencimiento de trámites trabados sin decisión (30 días sin movimiento) y su purga."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from onboarding_generico.application import (
    AssignCaseCommand,
    ExpireStaleSessions,
    ExpireStaleSessionsCommand,
    HandleManualReview,
    PurgeCommand,
    PurgeTenantData,
    ResolveCaseCommand,
    expire_stale_sessions,
    purge_tenant_data,
)
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import DocumentType, EventType, SessionState
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import STALLED_STATES, OnboardingSession
from onboarding_generico.domain.value_objects import FlowSpecRef, SessionId, SubjectRef, TenantId
from onboarding_generico.errors import ConcurrencyError, DomainError

PRINCIPAL = "svc-gdpr"
CREATED = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)

stalled_states = pytest.mark.parametrize("state", sorted(STALLED_STATES))


@pytest.fixture(autouse=True)
def _grant(container: Container, tenant: TenantId) -> None:
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]


def _add(
    container: Container,
    tenant_id: TenantId,
    state: SessionState,
    number: int = 1,
    **attributes: Any,
) -> SessionId:
    session_id = SessionId(f"{number:032x}")
    container.sessions.save(
        OnboardingSession(
            session_id=session_id,
            tenant_id=tenant_id,
            subject=SubjectRef("titular-1"),
            country="MX",
            document_type=DocumentType.INE_2019,
            tier="standard",
            spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
            state=state,
            version=1,
            created_at=CREATED,
            attributes=attributes,
        )
    )
    return session_id


def _event(container: Container, tenant: TenantId, session_id: SessionId, at: datetime) -> None:
    chain = AuditChain(
        tenant.value, session_id.value, container.sessions.audit_trail(tenant, session_id)
    )
    event = chain.append(
        EventType.SESSION_STATE_CHANGED, actor="revisor", attributes={}, occurred_at=at
    )
    container.sessions.append_audit_event(event)


def _sweep(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, now: datetime
) -> Any:
    monkeypatch.setattr(expire_stale_sessions, "utc_now", lambda: now)
    return ExpireStaleSessions(container).execute(
        ExpireStaleSessionsCommand(tenant_id=tenant.value, principal=PRINCIPAL)
    )


def _purge(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
    **options: Any,
) -> Any:
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: now)
    return PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=PRINCIPAL, **options)
    )


@stalled_states
@pytest.mark.parametrize(("days", "expires"), [(29, False), (30, True), (31, True)])
def test_a_session_without_movement_expires_after_thirty_days(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    state: SessionState,
    days: int,
    expires: bool,
) -> None:
    session_id = _add(container, tenant, state)
    moved = CREATED + timedelta(hours=1)
    _event(container, tenant, session_id, moved)
    now = moved + days * DAY

    result = _sweep(container, tenant, monkeypatch, now)

    session = container.sessions.get(tenant, session_id)
    trail = container.sessions.audit_trail(tenant, session_id)
    if not expires:
        assert result.sessions_expired == () and session.state is state and len(trail) == 1
        return
    assert result.sessions_expired == (session_id.value,)
    assert session.state is SessionState.EXPIRED and session.stalled_at == now
    assert dict(trail[-1].attributes) == {
        "previous_state": str(state),
        "state": "EXPIRED",
        "reason": "stalled",
    }
    verify_chain(trail)
    assert _sweep(container, tenant, monkeypatch, now).sessions_expired == ()


def test_a_session_without_events_counts_from_its_creation(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, SessionState.PENDING_REVIEW)

    assert _sweep(container, tenant, monkeypatch, CREATED + 29 * DAY).sessions_expired == ()
    swept = _sweep(container, tenant, monkeypatch, CREATED + 31 * DAY)
    assert swept.sessions_expired == (session_id.value,)


@stalled_states
def test_the_count_starts_at_the_latest_event(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, state: SessionState
) -> None:
    session_id = _add(container, tenant, state)
    moved = CREATED + 200 * DAY
    _event(container, tenant, session_id, moved)

    assert _sweep(container, tenant, monkeypatch, moved + 29 * DAY).sessions_expired == ()
    swept = _sweep(container, tenant, monkeypatch, moved + 30 * DAY)
    assert swept.sessions_expired == (session_id.value,)


@pytest.mark.parametrize(
    ("state", "attributes"),
    [
        (SessionState.DECIDED, {}),
        (SessionState.RETAINED, {}),
        (SessionState.BLOCKED, {}),
        (SessionState.RETAINED, {"purge_claimed": True}),
        (SessionState.BLOCKED, {"purge_claimed": True}),
    ],
)
def test_a_decided_file_never_expires(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    state: SessionState,
    attributes: dict[str, Any],
) -> None:
    session_id = _add(container, tenant, state, **attributes)
    before = container.sessions.get(tenant, session_id)

    assert _sweep(container, tenant, monkeypatch, CREATED + 4000 * DAY).sessions_expired == ()

    assert container.sessions.get(tenant, session_id) == before
    with pytest.raises(DomainError):
        before.expire_stalled(CREATED + 4000 * DAY)


@stalled_states
def test_the_purge_waits_seven_days_from_the_expiry(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, state: SessionState
) -> None:
    session_id = _add(container, tenant, state)
    expired = CREATED + 31 * DAY
    _sweep(container, tenant, monkeypatch, expired)

    for waited in (timedelta(0), 6 * DAY):
        early = _purge(container, tenant, monkeypatch, expired + waited)
        assert early.sessions_purged == () and early.failed == ()
    late = _purge(container, tenant, monkeypatch, expired + 7 * DAY)

    assert late.sessions_purged == (session_id.value,)
    marker = container.sessions.get(tenant, session_id)
    assert marker.state is SessionState.PURGED and "stalled_at" not in marker.attributes


def test_a_session_expired_by_its_deadline_is_purged_as_before(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, SessionState.EXPIRED)

    result = _purge(container, tenant, monkeypatch, CREATED + 8 * DAY)

    assert result.sessions_purged == (session_id.value,)


@pytest.mark.parametrize("request_kind", ["offboarding", "session"])
def test_an_erasure_request_does_not_wait(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, request_kind: str
) -> None:
    session_id = _add(container, tenant, SessionState.PENDING_REVIEW)
    expired = CREATED + 31 * DAY
    _sweep(container, tenant, monkeypatch, expired)
    options: dict[str, Any] = (
        {"shred_tenant_key": True}
        if request_kind == "offboarding"
        else {"session_id": session_id.value}
    )

    result = _purge(container, tenant, monkeypatch, expired, **options)

    assert result.sessions_purged == (session_id.value,)


def _open_case(container: Container, tenant: TenantId, session_id: SessionId) -> str:
    return container.human_review.open_case(tenant, session_id, reasons=["R1"]).case_id


def test_the_case_of_an_expired_session_is_discarded_on_assignment(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, SessionState.PENDING_REVIEW)
    case_id = _open_case(container, tenant, session_id)
    assert _sweep(container, tenant, monkeypatch, CREATED + 31 * DAY).sessions_expired

    view = HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=PRINCIPAL)
    )

    assert view is None
    assert container.human_review.get_case(tenant, case_id) is None


class _Interleaved:
    """Repositorio que ejecuta otra operación una sola vez, en el punto indicado."""

    def __init__(self, real: Any, point: str, hook: Callable[[], None]) -> None:
        self.real = real
        self.point = point
        self.hook: Callable[[], None] | None = hook

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.real, name)
        if name != self.point:
            return method

        def _call(*args: Any, **kwargs: Any) -> Any:
            hook, self.hook = self.hook, None
            if name == "get":
                found = method(*args, **kwargs)
                if hook is not None:
                    hook()
                return found
            if hook is not None:
                hook()
            return method(*args, **kwargs)

        return _call


def _assigned_case(container: Container, tenant: TenantId) -> tuple[SessionId, str]:
    session_id = _add(container, tenant, SessionState.PENDING_REVIEW)
    case_id = _open_case(container, tenant, session_id)
    HandleManualReview(container).assign_next(
        AssignCaseCommand(tenant_id=tenant.value, reviewer="ana", principal=PRINCIPAL)
    )
    return session_id, case_id


def _resolve(container: Container, tenant: TenantId, case_id: str) -> None:
    HandleManualReview(container).resolve(
        ResolveCaseCommand(
            tenant_id=tenant.value,
            case_id=case_id,
            reviewer="ana",
            outcome="APPROVED",
            principal=PRINCIPAL,
        )
    )


def test_a_reviewer_who_saves_first_beats_the_sweep(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, case_id = _assigned_case(container, tenant)
    real = container.sessions
    racing = _Interleaved(real, "save_with_audit", lambda: _resolve(container, tenant, case_id))
    object.__setattr__(container, "sessions", racing)

    result = _sweep(container, tenant, monkeypatch, datetime.now(UTC) + 31 * DAY)

    object.__setattr__(container, "sessions", real)
    assert result.sessions_expired == () and result.skipped_changed == (session_id.value,)
    session = real.get(tenant, session_id)
    assert session.state is SessionState.RETAINED and session.stalled_at is None
    trail = real.audit_trail(tenant, session_id)
    assert all(event.attributes.get("reason") != "stalled" for event in trail)
    verify_chain(trail)


def test_a_sweep_that_saves_first_beats_the_reviewer(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id, case_id = _assigned_case(container, tenant)
    real = container.sessions
    later = datetime.now(UTC) + 31 * DAY
    racing = _Interleaved(
        real, "get", lambda: _sweep(container, tenant, monkeypatch, later) and None
    )
    object.__setattr__(container, "sessions", racing)

    with pytest.raises(ConcurrencyError) as caught:
        _resolve(container, tenant, case_id)

    object.__setattr__(container, "sessions", real)
    assert caught.value.http_status == 409
    assert real.get(tenant, session_id).state is SessionState.EXPIRED
    trail = real.audit_trail(tenant, session_id)
    assert all(event.event_type is not EventType.REVIEW_RESOLVED for event in trail)
    verify_chain(trail)
