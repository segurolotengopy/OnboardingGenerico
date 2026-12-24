"""Informe de expedientes sin aviso de fin de relación: informa, no borra."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from offboarding_support import suspend
from test_record_relationship_end import CREATED, ENDED, SUBJECT, _add

from onboarding_generico.application import purge_tenant_data
from onboarding_generico.application.purge_tenant_data import PurgeCommand, PurgeTenantData
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.retention import UNNOTIFIED_ALERT_DAYS
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.handlers.gcp import jobs
from onboarding_generico.observability import configure_logging


@pytest.fixture(autouse=True)
def _wire(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    container.authorization.grant("svc-gdpr", tenant, {"tenant:purge"})  # type: ignore[attr-defined]
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    aws.reset_container(container)
    gcp.reset_container(container)
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _clock(monkeypatch: pytest.MonkeyPatch, age: timedelta) -> None:
    """Las sesiones de `_add` nacen minutos después de `CREATED`."""
    moment = CREATED + timedelta(minutes=1) + age
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: moment)


def _sweep(container: Container, tenant: TenantId, **options: Any) -> Any:
    return PurgeTenantData(container).execute(PurgeCommand(tenant_id=tenant.value, **options))


def _stored(container: Container, tenant: TenantId, *ids: SessionId) -> list[Any]:
    return [
        (container.sessions.get(tenant, i), container.sessions.audit_trail(tenant, i)) for i in ids
    ]


@pytest.mark.parametrize(("days", "listed"), [(364, False), (365, False), (366, True)])
def test_the_report_starts_after_the_threshold(
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    days: int,
    listed: bool,
) -> None:
    assert UNNOTIFIED_ALERT_DAYS == 365
    session_id = _add(container, tenant, 1)
    _clock(monkeypatch, timedelta(days=days))

    result = _sweep(container, tenant)

    assert result.unnotified == ((session_id.value,) if listed else ())


def test_only_retained_or_blocked_files_without_a_date_are_listed(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    retained = _add(container, tenant, 1)
    blocked = _add(container, tenant, 2, SessionState.BLOCKED)
    notified = _add(container, tenant, 3)
    current = container.sessions.get(tenant, notified)
    container.sessions.save(current.with_relationship_end(ENDED), expected_version=1)
    _add(container, tenant, 4, SessionState.DECIDED)
    _add(container, tenant, 5, SessionState.CREATED)
    _clock(monkeypatch, timedelta(days=400))

    result = _sweep(container, tenant)

    assert sorted(result.unnotified) == [retained.value, blocked.value]
    assert result.failed == ()
    assert result.sessions_purged == ()


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_report_neither_writes_nor_deletes(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    ids = (_add(container, tenant, 1), _add(container, tenant, 2, SessionState.BLOCKED))
    expired = _add(container, tenant, 3, SessionState.EXPIRED)
    before = _stored(container, tenant, *ids)
    _clock(monkeypatch, timedelta(days=40 * 365))

    result = _sweep(container, tenant, dry_run=dry_run)

    # La purga recorre los limitados antes que los retenidos.
    assert result.unnotified == (ids[1].value, ids[0].value)
    assert _stored(container, tenant, *ids) == before
    state = container.sessions.get(tenant, expired).state
    assert state is (SessionState.EXPIRED if dry_run else SessionState.PURGED)


def test_what_the_same_run_purges_is_not_listed(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Comercio no obligado y sin plazo propio: la baja purga aunque no haya aviso.
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {"jurisdiction": "MX", "retention": {"regulated_entity": False}}
    )
    session_id = _add(container, tenant, 1)
    _clock(monkeypatch, timedelta(days=400))
    suspend(container, tenant)

    result = _sweep(container, tenant, shred_tenant_key=True, dry_run=True)

    assert result.sessions_purged == (session_id.value,)
    assert result.unnotified == ()


def test_a_request_about_one_session_is_not_a_report(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, 1)
    _clock(monkeypatch, timedelta(days=400))

    result = _sweep(container, tenant, session_id=session_id.value, dry_run=True)

    assert result.unnotified == ()


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


def test_the_warning_names_every_session_and_no_subject(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    ids = [_add(container, tenant, n).value for n in range(1, 46)]
    _clock(monkeypatch, timedelta(days=400))

    _sweep(container, tenant)

    records = [json.loads(line) for line in log.getvalue().splitlines()]
    warnings = [r for r in records if r["message"] == "expedientes sin aviso de fin de relación"]
    assert {r["level"] for r in warnings} == {"WARNING"}
    assert {r["tenant_id"] for r in warnings} == {tenant.value}
    assert {r["fields"]["unnotified"] for r in warnings} == {45}
    assert [i for r in warnings for i in r["fields"]["session_ids"]] == ids
    assert SUBJECT not in log.getvalue()


def test_the_aws_invocations_return_the_report(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, 1)
    _clock(monkeypatch, timedelta(days=400))

    single = aws.gdpr_purge({"tenant_id": tenant.value, "dry_run": True}, None)
    sweep = aws.gdpr_purge({"mode": "RETENTION_SWEEP"}, None)

    assert json.loads(single["body"])["unnotified"] == [session_id.value]
    assert json.loads(sweep["body"])["results"][0]["unnotified"] == [session_id.value]


def test_a_dry_run_of_the_aws_sweep_deletes_nothing(container: Container, tenant: TenantId) -> None:
    expired = _add(container, tenant, 1, SessionState.EXPIRED)

    response = aws.gdpr_purge({"mode": "RETENTION_SWEEP", "dry_run": True}, None)

    assert json.loads(response["body"])["results"][0]["dry_run"] is True
    assert container.sessions.get(tenant, expired).state is SessionState.EXPIRED


def test_the_google_job_and_sweep_report_without_failing(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = _add(container, tenant, 1)
    _clock(monkeypatch, timedelta(days=400))

    result = gcp.purge_job({"tenant_id": tenant.value, "dry_run": True})
    sweep = gcp.retention_sweep_job()

    assert result["unnotified"] == [session_id.value]
    assert sweep["results"][0]["unnotified"] == [session_id.value]
    assert jobs.main(["purge", "--tenant-id", tenant.value]) == 0
    assert jobs.main(["retention-sweep"]) == 0


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_google_job_passes_the_dry_run_flag(
    container: Container, tenant: TenantId, dry_run: bool
) -> None:
    expired = _add(container, tenant, 1, SessionState.EXPIRED)
    flags = ["--dry-run"] if dry_run else []

    assert jobs.main(["purge", "--tenant-id", tenant.value, *flags]) == 0

    state = container.sessions.get(tenant, expired).state
    assert state is (SessionState.EXPIRED if dry_run else SessionState.PURGED)


def test_a_partial_report_says_so_and_the_next_run_goes_on(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_add(container, tenant, number).value for number in (1, 2, 3)]
    monkeypatch.setattr(purge_tenant_data, "SWEEP_READ_LIMIT", 2, raising=False)
    _clock(monkeypatch, timedelta(days=400))

    first = _sweep(container, tenant)
    second = _sweep(container, tenant)

    assert first.unnotified == tuple(ids[:2])
    assert first.as_dict()["scan_limit_reached"] is True
    assert second.unnotified == (ids[2], ids[0])
