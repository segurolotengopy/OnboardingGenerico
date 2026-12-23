"""Manejadores programados que vencen las sesiones sin decidir."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta

import pytest

from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.application.expire_stale_sessions import ExpiryIncompleteError
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId, utc_now
from onboarding_generico.errors import ConfigurationError, ValidationError
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp


@pytest.fixture(autouse=True)
def _inject_container(container: Container, tenant: TenantId) -> Iterator[None]:
    aws.reset_container(container)
    gcp.reset_container(container)
    provision_demo_tenant(container, tenant, principal="svc-gdpr")
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _overdue_session(container: Container, tenant: TenantId) -> SessionId:
    started = StartSession(container).execute(
        StartSessionCommand(
            tenant_id=tenant.value,
            subject_ref="subj-secreto",
            country="MX",
            document_type="INE_2019",
            principal="svc-gdpr",
        )
    )
    session_id = SessionId(started.session_id)
    session = container.sessions.get(tenant, session_id)
    past = utc_now() - timedelta(seconds=1)
    container.sessions.save(
        replace(session, expires_at=past, version=session.version + 1),
        expected_version=session.version,
    )
    return session_id


def test_the_aws_job_sweeps_the_configured_tenants(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _overdue_session(container, tenant)
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)

    response = aws.expire_sessions({"mode": "EXPIRY_SWEEP"}, None)

    body = json.loads(response["body"])
    assert body["results"][0]["sessions_expired"] == [session_id.value]
    assert "subj-secreto" not in response["body"]
    assert container.sessions.get(tenant, session_id).state is SessionState.EXPIRED


def test_the_aws_job_accepts_one_tenant_and_rejects_other_events(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    _overdue_session(container, tenant)
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    for job in (aws.expire_sessions, lambda event, _: gcp.expire_sessions_job(event)):
        with pytest.raises(ValidationError, match="no está configurado"):
            job({"tenant_id": "otro-inquilino"}, None)
    response = aws.expire_sessions({"tenant_id": tenant.value}, None)
    assert json.loads(response["body"])["results"][0]["expired_count"] == 1
    with pytest.raises(ValidationError):
        aws.expire_sessions({}, None)


def test_the_aws_job_fails_when_a_tenant_fails(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    monkeypatch.setenv("OG_TENANT_IDS", f"{tenant.value},sinpermiso")
    with pytest.raises(ExpiryIncompleteError, match="1 de 2"):
        aws.expire_sessions({"mode": "EXPIRY_SWEEP"}, None)


def test_the_gcp_job_goes_on_after_a_tenant_fails(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _overdue_session(container, tenant)
    monkeypatch.setenv("OG_TENANT_IDS", f"sinpermiso,{tenant.value}")
    with pytest.raises(ExpiryIncompleteError, match="1 de 2"):
        gcp.expire_sessions_job()
    assert container.sessions.get(tenant, session_id).state is SessionState.EXPIRED


def test_a_sweep_without_tenants_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_TENANT_IDS", raising=False)
    with pytest.raises(ConfigurationError):
        aws.expire_sessions({"mode": "EXPIRY_SWEEP"}, None)
    with pytest.raises(ConfigurationError):
        gcp.expire_sessions_job()


def test_the_gcp_job_expires_the_sessions(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _overdue_session(container, tenant)
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)

    result = gcp.expire_sessions_job({"tenant_id": tenant.value})

    assert result["results"][0]["sessions_expired"] == [session_id.value]
