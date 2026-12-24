"""Baja de un comercio: condiciones, secuencia `closing`, cortes y carreras (ADR-0024)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from offboarding_support import reactivate, suspend
from test_aws_tenant_state import _Table

from onboarding_generico.adapters.aws.persistence import DynamoDbIdempotencyStore
from onboarding_generico.application import purge_tenant_data
from onboarding_generico.application.purge_tenant_data import PurgeCommand, PurgeTenantData
from onboarding_generico.application.tenant_state import (
    OFFBOARDING_SCOPE,
    assert_tenant_operational,
)
from onboarding_generico.config import load_settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import DocumentType, SessionState
from onboarding_generico.domain.session import FlowSpecRef, OnboardingSession
from onboarding_generico.domain.value_objects import SessionId, SubjectRef, TenantId
from onboarding_generico.errors import DomainError, TenantSuspendedError

PRINCIPAL = "svc-gdpr"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
TWO_HOURS = timedelta(hours=2)
TICK = timedelta(microseconds=1)


@pytest.fixture(autouse=True)
def _wire(container: Container, tenant: TenantId) -> None:
    container.config.register_tenant(tenant)  # type: ignore[attr-defined]
    container.authorization.grant(PRINCIPAL, tenant, {"tenant:purge"})  # type: ignore[attr-defined]


def _add(container: Container, tenant: TenantId, number: int = 1) -> SessionId:
    session_id = SessionId(f"{number:032x}")
    container.sessions.save(
        OnboardingSession(
            session_id=session_id,
            tenant_id=tenant,
            subject=SubjectRef("titular-1"),
            country="MX",
            document_type=DocumentType.INE_2019,
            tier="standard",
            spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
            state=SessionState.PENDING_REVIEW,
            version=1,
            created_at=T0,
        )
    )
    return session_id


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


def _request(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, now: datetime
) -> Any:
    return _purge(container, tenant, monkeypatch, now, shred_tenant_key=True)


def _record(container: Container, tenant: TenantId) -> Any:
    return container.idempotency.result_for(tenant, OFFBOARDING_SCOPE, tenant.value)


def _shredded(container: Container, tenant: TenantId) -> bool:
    return container.keys.is_shredded(tenant)


class _Hook:
    """Puerto que ejecuta `action` una vez, al llamar a `method` cuando `when` se cumple."""

    def __init__(
        self,
        real: Any,
        method: str,
        action: Callable[[], None],
        *,
        when: Callable[..., bool] = lambda *args: True,
        after: bool = False,
    ) -> None:
        self.real, self.method, self.action = real, method, action
        self.when, self.after, self.fired = when, after, False

    def __getattr__(self, name: str) -> Any:
        original = getattr(self.real, name)
        if name != self.method:
            return original

        def call(*args: Any, **kwargs: Any) -> Any:
            if self.fired or not self.when(*args):
                return original(*args, **kwargs)
            self.fired = True
            if not self.after:
                self.action()
            result = original(*args, **kwargs)
            if self.after:
                self.action()
            return result

        return call


def _writes(status: str) -> Callable[..., bool]:
    """Coincide con el `record_result` que guarda la constancia en `status`."""
    return lambda tenant, scope, key, result: (
        scope == OFFBOARDING_SCOPE and result["status"] == status
    )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("config", [{}, {"active": False}], ids=["active", "no_suspension_id"])
def test_an_offboarding_without_suspension_is_rejected_and_writes_nothing(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
    dry_run: bool,
) -> None:
    container.config.register_tenant(tenant, config)  # type: ignore[attr-defined]
    session_id = _add(container, tenant)
    before = container.sessions.get(tenant, session_id)

    with pytest.raises(DomainError):
        _purge(container, tenant, monkeypatch, T0, shred_tenant_key=True, dry_run=dry_run)

    assert container.sessions.get(tenant, session_id) == before
    assert _record(container, tenant) is None and not _shredded(container, tenant)
    assert not container.locks.is_held(tenant, purge_tenant_data.PURGE_LOCK_RESOURCE)


def test_the_key_is_destroyed_only_two_hours_after_the_first_request(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(container, tenant)
    suspend(container, tenant)

    first = _request(container, tenant, monkeypatch, T0)
    assert len(first.sessions_purged) == 1 and not first.key_shredded
    # Repetir el pedido no reinicia la espera.
    assert not _request(container, tenant, monkeypatch, T0 + timedelta(hours=1)).key_shredded
    assert not _purge(container, tenant, monkeypatch, T0 + TWO_HOURS - TICK).key_shredded
    assert not _shredded(container, tenant)

    swept = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert swept.key_shredded and _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "completed"


def test_a_dry_run_sweep_never_closes(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)

    _purge(container, tenant, monkeypatch, T0 + TWO_HOURS, dry_run=True)

    assert not _shredded(container, tenant)


def test_reactivating_and_suspending_again_does_not_revive_the_request(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant, "r1")
    _request(container, tenant, monkeypatch, T0)
    reactivate(container, tenant)
    suspend(container, tenant, "r2")
    later = T0 + timedelta(days=1)

    assert not _purge(container, tenant, monkeypatch, later).key_shredded
    assert not _request(container, tenant, monkeypatch, later).key_shredded
    assert _record(container, tenant)["requested_at"] == later.isoformat()
    assert _purge(container, tenant, monkeypatch, later + TWO_HOURS).key_shredded


def test_a_reactivation_between_closing_and_the_reread_keeps_the_key(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)

    def wake() -> None:
        reactivate(container, tenant)
        # La API ya ve activo al comercio, pero también `closing`: rechaza.
        with pytest.raises(TenantSuspendedError):
            assert_tenant_operational(container, tenant)

    hook = _Hook(container.idempotency, "record_result", wake, when=_writes("closing"), after=True)
    object.__setattr__(container, "idempotency", hook)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert hook.fired and not result.key_shredded and not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"
    assert_tenant_operational(container, tenant)


def test_a_request_in_flight_stops_the_closing(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    hook = _Hook(
        container.idempotency,
        "record_result",
        lambda: _add(container, tenant, 7),
        when=_writes("closing"),
    )
    object.__setattr__(container, "idempotency", hook)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert hook.fired and not result.key_shredded and not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"
    assert _purge(container, tenant, monkeypatch, T0 + TWO_HOURS + TICK).key_shredded


class _PowerCutError(RuntimeError):
    pass


def _fail() -> None:
    raise _PowerCutError


def _closing_written(container: Container, tenant: TenantId) -> Callable[..., bool]:
    return lambda *args: (_record(container, tenant) or {}).get("status") == "closing"


#: Corte en cada paso: `(puerto, método, condición, después de hacer la llamada)`.
_CUTS: dict[str, tuple[str, str, str | None, bool]] = {
    "1_purge": ("storage", "delete_prefix", None, False),
    "3_closing_not_written": ("idempotency", "record_result", "closing", False),
    "3_closing_written": ("idempotency", "record_result", "closing", True),
    "4_reread": ("sessions", "list_by_state", "after_closing", False),
    "5_before_destroying": ("keys", "shred_tenant_key", None, False),
    "5_after_destroying": ("keys", "shred_tenant_key", None, True),
    "5_completed_not_written": ("idempotency", "record_result", "completed", False),
}


@pytest.mark.parametrize("cut", _CUTS)
def test_a_cut_in_any_step_is_resumed(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    # Una sesión rezagada, para que el paso 1 tenga algo que purgar.
    session_id = _add(container, tenant)
    port, method, condition, after = _CUTS[cut]
    real = getattr(container, port)
    options: dict[str, Any] = {}
    if condition == "after_closing":
        options["when"] = _closing_written(container, tenant)
    elif condition:
        options["when"] = _writes(condition)
    hook = _Hook(real, method, _fail, after=after, **options)
    object.__setattr__(container, port, hook)

    with pytest.raises(_PowerCutError):
        _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    object.__setattr__(container, port, real)
    assert hook.fired and _record(container, tenant)["status"] in {"pending", "closing"}

    _purge(container, tenant, monkeypatch, T0 + TWO_HOURS + timedelta(hours=1))

    assert _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "completed"
    assert container.sessions.get(tenant, session_id).state is SessionState.PURGED


def test_a_busy_lock_in_step_two_leaves_the_request_pending(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    real = container.locks

    def take() -> None:
        real.acquire(tenant, purge_tenant_data.PURGE_LOCK_RESOURCE, ttl_seconds=300)

    # Otra purga toma el cerrojo justo cuando se suelta.
    hook = _Hook(real, "release", take, after=True)
    object.__setattr__(container, "locks", hook)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert hook.fired and not result.key_shredded and not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"


@pytest.mark.parametrize("destroyed", [False, True])
def test_an_abandoned_closing_of_an_active_tenant_is_cleared_after_seven_hours(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, destroyed: bool
) -> None:
    container.idempotency.record_result(
        tenant,
        OFFBOARDING_SCOPE,
        tenant.value,
        {
            "status": "closing",
            "suspension_id": "r1",
            "requested_at": T0.isoformat(),
            "closing_at": T0.isoformat(),
        },
    )
    if destroyed:
        container.keys.shred_tenant_key(tenant)
    limit = T0 + timedelta(hours=7)

    _purge(container, tenant, monkeypatch, limit - TICK)
    assert _record(container, tenant)["status"] == "closing"

    _purge(container, tenant, monkeypatch, limit)
    # Con la clave ya destruida, la API sigue cerrada.
    assert _record(container, tenant)["status"] == ("closing" if destroyed else "pending")


def test_a_completed_offboarding_is_never_replaced(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)
    reactivate(container, tenant)
    with pytest.raises(TenantSuspendedError):
        assert_tenant_operational(container, tenant)
    suspend(container, tenant, "r2")

    result = _request(container, tenant, monkeypatch, T0 + timedelta(days=1))

    assert not result.key_shredded
    assert _record(container, tenant) == {"status": "completed", "suspension_id": "r1"}


def test_aws_reads_the_offboarding_record_consistently(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[dict[str, Any]] = []

    class _Recording(_Table):
        def get_item(self, **kwargs: Any) -> Any:
            reads.append(kwargs)
            return {}

    monkeypatch.setattr(DynamoDbIdempotencyStore, "_table", lambda self: _Recording())
    store = DynamoDbIdempotencyStore(load_settings({"OG_ENVIRONMENT": "test"}))

    assert store.result_for(TenantId("acme"), OFFBOARDING_SCOPE, "acme") is None
    assert reads[0]["ConsistentRead"] is True
