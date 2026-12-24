"""Baja de un comercio: condiciones, secuencia `closing`, cortes y carreras (ADR-0024)."""

from __future__ import annotations

import io
import json
import logging
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from offboarding_support import reactivate, suspend
from test_aws_tenant_state import _Table

from onboarding_generico.adapters.aws.persistence import DynamoDbIdempotencyStore
from onboarding_generico.adapters.inmemory import InMemoryMutexLock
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
from onboarding_generico.domain.value_objects import SessionId, SubjectRef, TenantId, utc_now
from onboarding_generico.errors import (
    ConcurrencyError,
    DomainError,
    TenantSuspendedError,
    ValidationError,
)
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.handlers.gcp import jobs
from onboarding_generico.observability import configure_logging

PRINCIPAL = "svc-gdpr"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
TWO_HOURS = timedelta(hours=2)
TICK = timedelta(microseconds=1)
_CAP_WARNING = "tope de lectura de la purga alcanzado: la próxima corrida continúa"


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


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
    """Coincide con la escritura que guarda la constancia en `status`."""
    return lambda tenant, scope, key, result: (
        scope == OFFBOARDING_SCOPE and result["status"] == status
    )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "config",
    [{}, {"suspension_id": "r1"}, {"active": False}],
    ids=["active", "active_with_leftover_id", "no_suspension_id"],
)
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


@pytest.mark.parametrize("leftover_id", [False, True])
def test_a_reactivation_between_closing_and_the_reread_keeps_the_key(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, leftover_id: bool
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)

    def wake() -> None:
        if leftover_id:
            # Activo con el identificador de la suspensión sin borrar.
            container.config.register_tenant(  # type: ignore[attr-defined]
                tenant, {"active": True, "suspension_id": "r1"}
            )
        else:
            reactivate(container, tenant)
        # La API ya ve activo al comercio, pero también `closing`: rechaza.
        with pytest.raises(TenantSuspendedError):
            assert_tenant_operational(container, tenant)

    hook = _Hook(container.idempotency, "replace_result", wake, when=_writes("closing"), after=True)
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
        "replace_result",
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
    "3_closing_not_written": ("idempotency", "replace_result", "closing", False),
    "3_closing_written": ("idempotency", "replace_result", "closing", True),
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
    assert _record(container, tenant)["status"] == ("completed" if destroyed else "closing")

    _purge(container, tenant, monkeypatch, limit)
    # Con la clave ya destruida, la API sigue cerrada.
    assert _record(container, tenant)["status"] == ("completed" if destroyed else "pending")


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


@pytest.mark.parametrize("handler", ["use_case", "aws", "gcp_job", "gcp_command"])
@pytest.mark.parametrize("exists", [False, True])
def test_an_offboarding_about_one_session_is_rejected_and_never_closes(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    exists: bool,
) -> None:
    session_id = _add(container, tenant) if exists else SessionId("f" * 32)
    suspend(container, tenant)
    payload = {"tenant_id": tenant.value, "session_id": session_id.value, "shred_tenant_key": True}
    aws.reset_container(container)
    gcp.reset_container(container)
    try:
        if handler == "gcp_command":
            argv = ["purge", "--tenant-id", tenant.value, "--session-id", session_id.value]
            assert jobs.main([*argv, "--shred-tenant-key"]) == 1
        else:
            with pytest.raises(ValidationError):
                if handler == "aws":
                    aws.gdpr_purge(payload, None)
                elif handler == "gcp_job":
                    gcp.purge_job(payload)
                else:
                    _request_one(container, tenant, monkeypatch, session_id)
    finally:
        aws.reset_container(None)
        gcp.reset_container(None)

    assert _record(container, tenant) is None
    later = utc_now() + timedelta(days=15 * 365)
    assert not _purge(container, tenant, monkeypatch, later).key_shredded
    assert not _shredded(container, tenant)


def _request_one(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, session_id: SessionId
) -> None:
    _purge(container, tenant, monkeypatch, T0, session_id=session_id.value, shred_tenant_key=True)


def test_with_the_key_destroyed_a_new_request_never_reopens_the_api(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant, "r1")
    _request(container, tenant, monkeypatch, T0)
    real = container.keys
    hook = _Hook(real, "shred_tenant_key", _fail, after=True)
    # Corte justo después de destruir la clave.
    object.__setattr__(container, "keys", hook)
    with pytest.raises(_PowerCutError):
        _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)
    object.__setattr__(container, "keys", real)
    assert _record(container, tenant)["status"] == "closing"

    reactivate(container, tenant)
    suspend(container, tenant, "r2")
    _request(container, tenant, monkeypatch, T0 + timedelta(days=1))
    reactivate(container, tenant)

    assert _record(container, tenant) == {"status": "completed", "suspension_id": "r1"}
    with pytest.raises(TenantSuspendedError):
        assert_tenant_operational(container, tenant)


@pytest.mark.parametrize("status", ["pending", "closing"])
def test_the_sweep_completes_the_record_of_a_destroyed_key(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    container.idempotency.record_result(
        tenant,
        OFFBOARDING_SCOPE,
        tenant.value,
        {
            "status": status,
            "suspension_id": "r1",
            "requested_at": T0.isoformat(),
            "closing_at": T0.isoformat(),
        },
    )
    container.keys.shred_tenant_key(tenant)

    _purge(container, tenant, monkeypatch, T0 + TICK)

    assert _record(container, tenant) == {"status": "completed", "suspension_id": "r1"}


def test_an_invalid_configuration_does_not_lose_the_sweep(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    session_id = _add(container, tenant)
    # Un trámite vencido que el barrido purga antes de evaluar la baja.
    expired = container.sessions.get(tenant, session_id).transition_to(SessionState.EXPIRED)
    container.sessions.save(expired, expected_version=1)
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {"active": False, "suspension_id": "r1", "jurisdiction": "no válida"}
    )

    result = _purge(container, tenant, monkeypatch, T0 + timedelta(days=30))

    assert result.sessions_purged == (session_id.value,)
    assert result.offboarding_error == "OG_CONFIGURATION" and not result.key_shredded
    assert result.as_dict()["offboarding_error"] == result.offboarding_error
    assert not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"


def test_the_api_reads_the_active_flag_before_the_record(
    container: Container, tenant: TenantId
) -> None:
    def close() -> None:
        container.idempotency.record_result(
            tenant, OFFBOARDING_SCOPE, tenant.value, {"status": "closing"}
        )

    # La purga guarda `closing` entre las dos lecturas de la API.
    hook = _Hook(container.config, "is_tenant_active", close, after=True)
    object.__setattr__(container, "config", hook)

    with pytest.raises(TenantSuspendedError):
        assert_tenant_operational(container, tenant)
    assert hook.fired


def _assert_untouched(container: Container, tenant: TenantId, session_id: SessionId) -> None:
    assert container.sessions.get(tenant, session_id).state is SessionState.PENDING_REVIEW
    assert not _shredded(container, tenant)


def test_an_annulled_offboarding_does_not_purge_live_sessions(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant, "r1")
    _request(container, tenant, monkeypatch, T0)
    reactivate(container, tenant)
    session_id = _add(container, tenant)
    suspend(container, tenant, "r2")

    _purge(container, tenant, monkeypatch, T0 + timedelta(days=1))

    _assert_untouched(container, tenant, session_id)


def test_a_failure_in_the_sweep_stops_the_closing_before_purging_more(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    session_id = _add(container, tenant, 1)
    broken = _add(container, tenant, 2)
    expired = container.sessions.get(tenant, broken).transition_to(SessionState.EXPIRED)
    container.sessions.save(
        replace(expired, attributes={"stalled_at": "no es una fecha"}), expected_version=1
    )

    result = _purge(container, tenant, monkeypatch, T0 + timedelta(days=30))

    assert result.failed == (broken.value,)
    _assert_untouched(container, tenant, session_id)


#: Formas de invocar la purga: `(nube, barrido)`.
_JOBS = [("aws", False), ("aws", True), ("gcp", False), ("gcp", True)]


def _job_fails(
    cloud: str, sweep: bool, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, *, shred: bool
) -> None:
    """Invoca el trabajo real y exige que termine en error."""
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    if cloud == "aws":
        event: dict[str, Any] = (
            {"mode": "RETENTION_SWEEP"}
            if sweep
            else {"tenant_id": tenant.value, "shred_tenant_key": shred}
        )
        # Lambda cuenta como error la excepción que sale del manejador.
        with pytest.raises(aws.PurgeIncompleteError):
            aws.gdpr_purge(event, None)
        return
    argv = ["retention-sweep"] if sweep else ["purge", "--tenant-id", tenant.value]
    if shred and not sweep:
        argv.append("--shred-tenant-key")
    assert jobs.main(argv) == 1


@pytest.fixture()
def _handlers(container: Container) -> Iterator[None]:
    aws.reset_container(container)
    gcp.reset_container(container)
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


@pytest.mark.usefixtures("_handlers")
@pytest.mark.parametrize(("cloud", "sweep"), _JOBS)
def test_a_failed_destruction_fails_the_job_and_is_resumed(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    cloud: str,
    sweep: bool,
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: T0 + TWO_HOURS)
    real = container.keys

    def pending_versions() -> None:
        raise ConcurrencyError("quedan versiones sin destruir")

    hook = _Hook(real, "shred_tenant_key", pending_versions)
    object.__setattr__(container, "keys", hook)

    _job_fails(cloud, sweep, tenant, monkeypatch, shred=True)

    object.__setattr__(container, "keys", real)
    assert hook.fired and not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "closing"
    reactivate(container, tenant)
    with pytest.raises(TenantSuspendedError):
        assert_tenant_operational(container, tenant)
    suspend(container, tenant)

    _purge(container, tenant, monkeypatch, T0 + TWO_HOURS + TICK)

    assert _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "completed"


@pytest.mark.usefixtures("_handlers")
@pytest.mark.parametrize(("cloud", "sweep"), _JOBS)
def test_an_invalid_configuration_keeps_the_purge_and_fails_the_job(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    cloud: str,
    sweep: bool,
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    session_id = _add(container, tenant)
    expired = container.sessions.get(tenant, session_id).transition_to(SessionState.EXPIRED)
    container.sessions.save(expired, expected_version=1)
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {"active": False, "suspension_id": "r1", "jurisdiction": "no válida"}
    )
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: T0 + timedelta(days=30))

    _job_fails(cloud, sweep, tenant, monkeypatch, shred=False)

    assert container.sessions.get(tenant, session_id).state is SessionState.PURGED
    assert not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"


def test_a_purge_of_one_session_never_closes_a_due_offboarding(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    session_id = _add(container, tenant)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS, session_id=session_id.value)

    assert result.sessions_purged == (session_id.value,) and not result.key_shredded
    assert not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"


class _OnStatusWrite:
    """Ejecuta `action` una vez antes de escribir la constancia en `status`, con cualquier método.

    No depende de si la escritura es condicionada: la carrera se comprueba por sus efectos.
    """

    def __init__(self, real: Any, status: str, action: Callable[[], None]) -> None:
        self.real, self.status, self.action, self.fired = real, status, action, False

    def __getattr__(self, name: str) -> Any:
        original = getattr(self.real, name)
        if name not in {"record_result", "replace_result"}:
            return original

        def call(*args: Any, **kwargs: Any) -> Any:
            if not self.fired and _writes(self.status)(*args):
                self.fired = True
                self.action()
            return original(*args, **kwargs)

        return call


_LOCK_EXPIRED = 301.0
_WAIT_SECONDS = 10


def _expiring_locks(container: Container) -> list[float]:
    """Cerrojos con reloj propio: avanzarlo imita una pasada detenida más que el cerrojo."""
    clock = [0.0]
    locks = InMemoryMutexLock(clock=lambda: clock[0])
    object.__setattr__(container, "locks", locks)
    return clock


def _stale_pass_while_another_destroys(
    container: Container,
    tenant: TenantId,
    stale_pass: Callable[[], Any],
    before_other: Callable[[], None] = lambda: None,
) -> None:
    """Detiene `stale_pass` antes de escribir `pending` y deja a otra pasada a punto de destruir."""
    clock = _expiring_locks(container)
    about_to_destroy, destroy = threading.Event(), threading.Event()
    failures: list[BaseException] = []

    def pause() -> None:
        about_to_destroy.set()
        assert destroy.wait(_WAIT_SECONDS)

    object.__setattr__(container, "keys", _Hook(container.keys, "shred_tenant_key", pause))

    def sweep() -> None:
        try:
            PurgeTenantData(container).execute(
                PurgeCommand(tenant_id=tenant.value, principal=PRINCIPAL)
            )
        except BaseException as exc:
            failures.append(exc)

    other = threading.Thread(target=sweep)

    def overtake() -> None:
        clock[0] += _LOCK_EXPIRED
        before_other()
        other.start()
        assert about_to_destroy.wait(_WAIT_SECONDS)

    hook = _OnStatusWrite(container.idempotency, "pending", overtake)
    object.__setattr__(container, "idempotency", hook)
    try:
        stale_pass()
        assert hook.fired and _record(container, tenant)["status"] == "closing"
        reactivate(container, tenant)
        with pytest.raises(TenantSuspendedError):
            assert_tenant_operational(container, tenant)
    finally:
        destroy.set()
        if other.ident is not None:
            other.join(_WAIT_SECONDS)

    assert not other.is_alive() and not failures
    assert _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "completed"


def test_a_stale_revert_never_reopens_the_closing_of_another_pass(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    # Una petición en vuelo hace que la primera pasada quiera volver a `pending`.
    hook = _OnStatusWrite(container.idempotency, "closing", lambda: _add(container, tenant, 7))
    object.__setattr__(container, "idempotency", hook)

    _stale_pass_while_another_destroys(
        container, tenant, lambda: _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)
    )


def test_a_stale_withheld_note_never_reopens_the_closing_of_another_pass(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    session_id = _add(container, tenant)
    decided = container.sessions.get(tenant, session_id)
    container.sessions.save(
        replace(decided, state=SessionState.DECIDED, version=2), expected_version=1
    )

    def file_disappears() -> None:
        current = container.sessions.get(tenant, session_id)
        assert current.state is not SessionState.PURGED
        container.sessions.save(
            replace(current, state=SessionState.PURGED, version=current.version + 1),
            expected_version=current.version,
        )

    _stale_pass_while_another_destroys(
        container,
        tenant,
        lambda: _request(container, tenant, monkeypatch, T0 + TWO_HOURS),
        file_disappears,
    )


def test_of_two_simultaneous_requests_only_the_first_writes(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    clock = _expiring_locks(container)
    added: list[SessionId] = []

    def other_request() -> None:
        clock[0] += _LOCK_EXPIRED
        _request(container, tenant, monkeypatch, T0)
        added.append(_add(container, tenant, 5))

    hook = _OnStatusWrite(container.idempotency, "pending", other_request)
    object.__setattr__(container, "idempotency", hook)

    with pytest.raises(ConcurrencyError):
        _request(container, tenant, monkeypatch, T0 + timedelta(hours=1))

    assert _record(container, tenant)["requested_at"] == T0.isoformat()
    # El pedido rechazado no llegó a purgar.
    _assert_untouched(container, tenant, added[0])


def test_two_passes_in_the_same_instant_write_different_closings(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    real = container.keys
    closings: list[Any] = []

    for _ in range(2):
        object.__setattr__(container, "keys", _Hook(real, "shred_tenant_key", _fail))
        with pytest.raises(_PowerCutError):
            _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)
        closings.append(_record(container, tenant))

    assert closings[0]["closing_at"] == closings[1]["closing_at"]
    assert closings[0] != closings[1]


@pytest.mark.parametrize("other", ["cleans_after_reactivation", "writes_its_own_closing"])
def test_a_pass_that_lost_its_closing_never_destroys_the_key(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, other: str
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    clock = _expiring_locks(container)
    real_keys = container.keys

    def overtake() -> None:
        clock[0] += _LOCK_EXPIRED
        if other == "cleans_after_reactivation":
            reactivate(container, tenant)
            _purge(container, tenant, monkeypatch, T0 + TWO_HOURS + timedelta(hours=7))
            assert _record(container, tenant)["status"] == "pending"
            return
        # La otra pasada se corta antes de destruir y deja su `closing`, del mismo instante.
        object.__setattr__(container, "keys", _Hook(real_keys, "shred_tenant_key", _fail))
        with pytest.raises(_PowerCutError):
            _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)
        object.__setattr__(container, "keys", real_keys)

    hook = _Hook(
        container.sessions, "list_by_state", overtake, when=_closing_written(container, tenant)
    )
    object.__setattr__(container, "sessions", hook)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert hook.fired and not result.key_shredded and not _shredded(container, tenant)
    if other == "cleans_after_reactivation":
        assert _record(container, tenant)["status"] == "pending"
        assert_tenant_operational(container, tenant)
    else:
        assert _record(container, tenant)["status"] == "closing"


def test_cleaning_an_abandoned_closing_never_replaces_a_newer_one(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = {
        "status": "closing",
        "suspension_id": "r1",
        "requested_at": T0.isoformat(),
        "closing_at": T0.isoformat(),
        "closing_id": "a",
    }
    newer = {**old, "closing_at": (T0 + timedelta(hours=7)).isoformat(), "closing_id": "b"}
    store = container.idempotency
    store.record_result(tenant, OFFBOARDING_SCOPE, tenant.value, old)

    def another_closing() -> None:
        store.record_result(tenant, OFFBOARDING_SCOPE, tenant.value, newer)

    hook = _OnStatusWrite(store, "pending", another_closing)
    object.__setattr__(container, "idempotency", hook)

    _purge(container, tenant, monkeypatch, T0 + timedelta(hours=7))

    assert hook.fired and _record(container, tenant) == newer


@pytest.mark.parametrize("change", ["requested_again", "removed"])
def test_a_closing_that_cannot_be_written_stops_before_destroying(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    store = container.idempotency
    newer = {
        "status": "pending",
        "suspension_id": "r1",
        "requested_at": (T0 + timedelta(hours=1)).isoformat(),
    }

    def another_writer() -> None:
        if change == "removed":
            # La API puede borrar entradas de este almacén (ADR-0024, constancia borrada).
            store._entries.clear()  # type: ignore[attr-defined]
        else:
            store.record_result(tenant, OFFBOARDING_SCOPE, tenant.value, newer)

    hook = _OnStatusWrite(store, "closing", another_writer)
    object.__setattr__(container, "idempotency", hook)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert hook.fired and not result.key_shredded and not _shredded(container, tenant)
    assert _record(container, tenant) == (None if change == "removed" else newer)


def _statuses_written(container: Container) -> list[str]:
    """Registra los estados que la baja intenta guardar en su constancia."""
    real = container.idempotency
    written: list[str] = []

    class _Recorder:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def replace_result(
            self, tenant_id: Any, scope: str, key: str, result: Any, **kw: Any
        ) -> Any:
            if scope == OFFBOARDING_SCOPE:
                written.append(result["status"])
            return real.replace_result(tenant_id, scope, key, result, **kw)

    object.__setattr__(container, "idempotency", _Recorder())
    return written


@pytest.mark.parametrize("requested", [False, True], ids=["sweep", "repeated_request"])
def test_a_partial_walk_never_closes_and_repeating_completes_it(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, requested: bool
) -> None:
    ids = [_add(container, tenant, number) for number in (1, 2, 3)]
    suspend(container, tenant)
    container.idempotency.record_result(
        tenant,
        OFFBOARDING_SCOPE,
        tenant.value,
        {"status": "pending", "suspension_id": "r1", "requested_at": T0.isoformat()},
    )
    monkeypatch.setattr(purge_tenant_data, "OFFBOARDING_READ_LIMIT", 1, raising=False)
    written = _statuses_written(container)
    options: dict[str, Any] = {"shred_tenant_key": True} if requested else {}

    first = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS, **options)

    assert not first.key_shredded and not _shredded(container, tenant)
    assert first.scan_limit_reached is True and "closing" not in written
    assert _record(container, tenant)["status"] == "pending"

    for _ in ids:
        last = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS, **options)
        if last.key_shredded:
            break

    assert last.key_shredded and _shredded(container, tenant)
    assert all(container.sessions.get(tenant, i).state is SessionState.PURGED for i in ids)


def test_a_withheld_key_after_a_partial_walk_gives_no_date(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in (1, 2):
        session_id = _add(container, tenant, number)
        session = container.sessions.get(tenant, session_id)
        container.sessions.save(
            replace(
                session,
                state=SessionState.RETAINED,
                attributes={"relationship_ended_at": T0.isoformat()},
                version=2,
            ),
            expected_version=1,
        )
    suspend(container, tenant)
    monkeypatch.setattr(purge_tenant_data, "OFFBOARDING_READ_LIMIT", 1, raising=False)

    result = _request(container, tenant, monkeypatch, T0)

    assert result.key_withheld and result.scan_limit_reached is True
    assert _record(container, tenant)["purgeable_from"] is None


class _Injecting:
    """Repositorio que ejecuta `action` una vez, al listar por primera vez el estado `on`."""

    def __init__(self, real: Any, on: SessionState, action: Callable[[], None]) -> None:
        self.real, self.on, self.action = real, on, action
        self.fired = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def list_by_state(self, tenant_id: Any, state: SessionState, **kw: Any) -> Any:
        found = self.real.list_by_state(tenant_id, state, **kw)
        if state is self.on and not self.fired:
            self.fired = True
            self.action()
        return found


def _inject(container: Container, on: SessionState, action: Callable[[], None]) -> _Injecting:
    injecting = _Injecting(container.sessions, on, action)
    object.__setattr__(container, "sessions", injecting)
    return injecting


def _move(
    container: Container, tenant: TenantId, session_id: SessionId, state: SessionState
) -> None:
    session = container.sessions.get(tenant, session_id)
    container.sessions.save(
        replace(session, state=state, version=session.version + 1),
        expected_version=session.version,
    )


@pytest.mark.parametrize("change", ["created", "moved"])
def test_a_session_appearing_in_a_walked_state_is_purged_in_the_same_pass(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    first = _add(container, tenant, 1)
    late = SessionId(f"{2:032x}")
    if change == "moved":
        _add(container, tenant, 2)
        _move(container, tenant, late, SessionState.FAILED)
        # `COLLECTING` se recorre antes que `FAILED`.
        action = lambda: _move(container, tenant, late, SessionState.COLLECTING)  # noqa: E731
        on = SessionState.PROCESSING
    else:
        action = lambda: _add(container, tenant, 2)  # noqa: E731
        on = SessionState.DECIDED
    suspend(container, tenant)
    injected = _inject(container, on, action)

    result = _request(container, tenant, monkeypatch, T0)

    assert injected.fired and result.failed == ()
    assert sorted(result.sessions_purged) == [first.value, late.value]
    assert result.scan_limit_reached is False


def test_a_leftover_of_the_offboarding_is_never_silent(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
) -> None:
    suspend(container, tenant)
    # Sin nada que purgar no hay vuelta de repaso: queda el aviso.
    _inject(container, SessionState.DECIDED, lambda: _add(container, tenant, 1))

    result = _request(container, tenant, monkeypatch, T0)

    assert result.sessions_purged == () and result.scan_limit_reached is True
    assert _CAP_WARNING in log.getvalue()


def test_the_repeated_rounds_share_the_read_budget(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add(container, tenant, 1)
    suspend(container, tenant)
    monkeypatch.setattr(purge_tenant_data, "OFFBOARDING_READ_LIMIT", 3)
    real = container.sessions
    numbers = iter(range(2, 20))

    class _Endless(_Injecting):
        def list_by_state(self, tenant_id: Any, state: SessionState, **kw: Any) -> Any:
            found = self.real.list_by_state(tenant_id, state, **kw)
            # Cada vuelta deja una sesión nueva en un estado ya recorrido.
            if state is SessionState.DECIDED and kw.get("limit") != 1:
                _add(container, tenant, next(numbers))
            return found

    object.__setattr__(container, "sessions", _Endless(real, SessionState.DECIDED, lambda: None))

    result = _request(container, tenant, monkeypatch, T0)

    assert len(result.sessions_purged) == 3 and result.scan_limit_reached is True


def test_a_dry_run_sees_a_limited_file_behind_a_purgeable_one(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in (1, 2):
        session_id = _add(container, tenant, number)
        _move(container, tenant, session_id, SessionState.BLOCKED)
    purgeable = container.sessions.get(tenant, SessionId(f"{1:032x}"))
    container.sessions.save(
        replace(
            purgeable,
            attributes={
                "erasure_requested_at": T0.isoformat(),
                "relationship_ended_at": T0.isoformat(),
            },
            version=purgeable.version + 1,
        ),
        expected_version=purgeable.version,
    )
    suspend(container, tenant)

    later = T0.replace(year=T0.year + 20)
    result = _purge(container, tenant, monkeypatch, later, shred_tenant_key=True, dry_run=True)

    assert result.sessions_purged == (purgeable.session_id.value,) and result.retained == ()
    assert result.key_withheld is True


def test_the_offboarding_does_not_use_the_cursor_of_the_sweep(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_add(container, tenant, number) for number in (1, 2, 3, 4)]
    for session_id in ids:
        _move(container, tenant, session_id, SessionState.RETAINED)
    monkeypatch.setattr(purge_tenant_data, "SWEEP_READ_LIMIT", 2)
    monkeypatch.setattr(purge_tenant_data, "OFFBOARDING_READ_LIMIT", 2)
    first_two = [i.value for i in ids[:2]]

    swept = _purge(container, tenant, monkeypatch, T0)
    suspend(container, tenant)
    requested = _request(container, tenant, monkeypatch, T0)

    assert [r["session_id"] for r in swept.retained] == first_two
    assert [r["session_id"] for r in requested.retained] == first_two


@pytest.mark.parametrize("limit", [1, 10])
def test_the_purge_warns_only_when_it_reaches_a_limit(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
    limit: int,
) -> None:
    for number in (1, 2):
        _move(container, tenant, _add(container, tenant, number), SessionState.RETAINED)
    monkeypatch.setattr(purge_tenant_data, "SWEEP_READ_LIMIT", limit)

    _purge(container, tenant, monkeypatch, T0)

    records = [json.loads(line) for line in log.getvalue().splitlines()]
    warnings = [r for r in records if r["message"] == _CAP_WARNING]
    assert [r["level"] for r in warnings] == (["WARNING"] if limit == 1 else [])


class _StoreError(Exception):
    """Error del almacén de cerrojos que no significa «ocupado»."""


class _FailingLocks:
    """Cerrojo en memoria en el que fallan las llamadas elegidas."""

    def __init__(
        self,
        real: Any,
        method: str,
        *,
        from_call: int = 1,
        error: type[Exception] = _StoreError,
    ) -> None:
        self.real, self.method, self.from_call, self.calls = real, method, from_call, 0
        self.error = error

    def __getattr__(self, name: str) -> Any:
        original = getattr(self.real, name)
        if name != self.method:
            return original

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.calls >= self.from_call:
                raise self.error("detalle del almacén")
            return original(*args, **kwargs)

        return call


def test_a_failed_release_does_not_change_the_result(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    session_id = _add(container, tenant)
    suspend(container, tenant)
    object.__setattr__(container, "locks", _FailingLocks(container.locks, "release"))

    result = _request(container, tenant, monkeypatch, T0)

    assert result.sessions_purged == (session_id.value,)
    assert "no se pudo soltar el cerrojo de la purga" in log.getvalue()
    assert "_StoreError" in log.getvalue() and "detalle del almacén" not in log.getvalue()


def test_a_failed_release_keeps_the_original_error(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("falló la purga")

    object.__setattr__(container, "locks", _FailingLocks(container.locks, "release"))
    monkeypatch.setattr(PurgeTenantData, "_run", fail)

    with pytest.raises(RuntimeError, match="falló la purga"):
        _purge(container, tenant, monkeypatch, T0)


def test_a_lock_error_in_step_two_propagates_and_keeps_the_key(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    # La primera toma es la del barrido; la segunda, la del cierre de la baja.
    object.__setattr__(container, "locks", _FailingLocks(container.locks, "acquire", from_call=2))

    with pytest.raises(_StoreError):
        _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"


def test_a_closing_blocked_by_the_own_unreleased_lock_is_reported(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    object.__setattr__(container, "locks", _FailingLocks(container.locks, "release"))

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert result.offboarding_error == "OG_LOCK_UNAVAILABLE" and not result.key_shredded
    assert not _shredded(container, tenant)
    assert _record(container, tenant)["status"] == "pending"
    assert "detalle del almacén" not in log.getvalue()


def test_a_failed_release_after_closing_keeps_the_completed_offboarding(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(container, tenant)
    _request(container, tenant, monkeypatch, T0)
    locks = _FailingLocks(container.locks, "release", from_call=2)
    object.__setattr__(container, "locks", locks)

    result = _purge(container, tenant, monkeypatch, T0 + TWO_HOURS)

    assert locks.calls == 2 and result.key_shredded and result.offboarding_error is None
    assert _record(container, tenant)["status"] == "completed"


def test_a_lock_that_was_no_longer_owned_is_warned(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    monkeypatch.setattr(InMemoryMutexLock, "release", lambda *args: False)

    _purge(container, tenant, monkeypatch, T0)

    assert "el cerrojo de la purga ya no era propio al soltarlo" in log.getvalue()


class _CallableCodeError(Exception):
    """Como los errores de algunos SDK: `code` es un método y no un texto."""

    def code(self) -> str:
        return "detalle del SDK"

    def __repr__(self) -> str:
        return "detalle del SDK"


def test_the_release_warning_never_writes_a_non_text_code(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    locks = _FailingLocks(container.locks, "release", error=_CallableCodeError)
    object.__setattr__(container, "locks", locks)

    _purge(container, tenant, monkeypatch, T0)

    records = [json.loads(line) for line in log.getvalue().splitlines()]
    (warning,) = [r for r in records if r["message"].startswith("no se pudo soltar")]
    assert warning["fields"] == {"code": "_CallableCodeError"}
