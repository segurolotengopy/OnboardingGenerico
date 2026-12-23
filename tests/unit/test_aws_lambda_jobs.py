"""Manejadores de AWS sin sesión de usuario: salud, purga y disparador de Cognito."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConfigurationError, ValidationError
from onboarding_generico.handlers.aws import lambda_handlers as aws


@pytest.fixture(autouse=True)
def _inject_container(container: Container, tenant: TenantId) -> Iterator[None]:
    aws.reset_container(container)
    provision_demo_tenant(container, tenant, principal="svc-gdpr")
    yield
    aws.reset_container(None)
    aws.set_tenant_of_client(None)


def _session(container: Container, tenant: TenantId) -> str:
    command = StartSessionCommand(
        tenant_id=tenant.value,
        subject_ref="subj-secreto",
        country="MX",
        document_type="INE_2019",
        principal="svc-gdpr",
    )
    session_id = StartSession(container).execute(command).session_id
    # Solo algunos estados admiten pasar a `PURGED`; se cancela la sesión.
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(session.transition_to(SessionState.CANCELLED))
    return session_id


def _record(sequence: str, tenant: str, session_id: str | None) -> dict[str, Any]:
    image: dict[str, Any] = {"entity_type": {"S": "ERASURE_REQUEST"}}
    if session_id is not None:
        image["session_id"] = {"S": session_id}
    return {
        "dynamodb": {
            "SequenceNumber": sequence,
            "Keys": {"PK": {"S": f"TENANT#{tenant}"}},
            "NewImage": image,
        }
    }


@pytest.mark.parametrize("path", ["/healthz", "/v1/healthz"])
def test_healthz_needs_no_identity_and_touches_nothing(path: str) -> None:
    aws.reset_container(None)
    response = aws.api_sessions({"httpMethod": "GET", "path": path}, None)
    assert response["statusCode"] == 200
    assert json.loads(response["body"]) == {"status": "ok"}
    assert aws._container is None


@pytest.mark.parametrize("path", ["/v1/sessions", "/v1/sessions/x/healthz"])
def test_only_the_health_route_skips_the_identity(path: str) -> None:
    assert aws.api_sessions({"httpMethod": "GET", "path": path}, None)["statusCode"] == 401


def test_a_bad_record_does_not_stop_the_batch(container: Container, tenant: TenantId) -> None:
    first, second = _session(container, tenant), _session(container, tenant)
    response = aws.gdpr_purge(
        {
            "Records": [
                _record("1", tenant.value, first),
                _record("2", tenant.value, None),
                {"basura": True},
                _record("4", "MAL", second),
                _record("5", tenant.value, second),
            ]
        },
        None,
    )
    assert response["batchItemFailures"] == [{"itemIdentifier": "2"}, {"itemIdentifier": "4"}]
    assert [f["item"] for f in response["failed"]] == ["2", "", "4"]
    assert [r["sessions_purged"] for r in response["results"]] == [[first], [second]]
    assert "subj-secreto" not in json.dumps(response)


def test_an_incomplete_purge_is_returned_for_retry(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    monkeypatch.setattr(aws, "_purge", lambda command: {"failed": ["s"]})
    response = aws.gdpr_purge({"Records": [_record("7", tenant.value, "a" * 32)]}, None)
    assert response["batchItemFailures"] == [{"itemIdentifier": "7"}]


def test_the_sweep_walks_the_configured_tenants(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    monkeypatch.setenv("OG_TENANT_IDS", f" {tenant.value}, MAL ")
    response = aws.gdpr_purge({"mode": "RETENTION_SWEEP", "source": "scheduler"}, None)
    body = json.loads(response["body"])
    assert [r["tenant_id"] for r in body["results"]] == [tenant.value]
    assert [f["tenant_id"] for f in body["failed"]] == ["MAL"]


def test_a_sweep_without_tenants_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_TENANT_IDS", raising=False)
    with pytest.raises(ConfigurationError):
        aws.gdpr_purge({"mode": "RETENTION_SWEEP"}, None)


def test_the_direct_form_still_works_and_reports_failed(tenant: TenantId) -> None:
    response = aws.gdpr_purge({"tenant_id": tenant.value, "dry_run": True}, None)
    body = json.loads(response["body"])
    assert body["dry_run"] is True
    assert body["failed"] == []
    with pytest.raises(ValidationError):
        aws.gdpr_purge({}, None)


def _token_event(client_id: str) -> dict[str, Any]:
    return {
        "version": "3",
        "triggerSource": "TokenGeneration_ClientCredentials",
        "callerContext": {"clientId": client_id},
        "request": {"clientMetadata": {"tenant_id": "globex"}, "scopes": []},
        "response": {"claimsAndScopeOverrideDetails": None},
    }


def test_the_trigger_adds_the_tenant_of_the_client_to_the_access_token() -> None:
    aws.set_tenant_of_client({"client-acme": "acme"}.get)
    event = aws.pre_token_generation(_token_event("client-acme"), None)
    details = event["response"]["claimsAndScopeOverrideDetails"]
    assert details == {"accessTokenGeneration": {"claimsToAddOrOverride": {"tenant_id": "acme"}}}


@pytest.mark.parametrize("client_id", ["", "desconocido", "client-roto"])
def test_the_trigger_issues_no_token_without_a_tenant(client_id: str) -> None:
    aws.set_tenant_of_client({"client-roto": "NO VALIDO"}.get)
    with pytest.raises(aws.TenantNotAssignedError):
        aws.pre_token_generation(_token_event(client_id), None)


def test_the_default_source_is_the_platform_configuration(container: Container) -> None:
    with pytest.raises(aws.TenantNotAssignedError):
        aws.pre_token_generation(_token_event("client-acme"), None)
    container.config._platform["cognito/clients/client-acme/tenant_id"] = "acme"  # type: ignore[attr-defined]
    assert aws.pre_token_generation(_token_event("client-acme"), None)["response"]
