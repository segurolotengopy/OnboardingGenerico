"""Manejadores de AWS sin sesión de usuario: salud, purga y disparador de Cognito."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from onboarding_generico.adapters.aws.ai import BedrockLlm
from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.config import Settings
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import (
    AuthorizationError,
    ConfigurationError,
    ValidationError,
)
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.observability import configure_logging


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
                _record("4", "MAL", second),
                _record("5", tenant.value, second),
            ]
        },
        None,
    )
    assert response["batchItemFailures"] == [{"itemIdentifier": "2"}, {"itemIdentifier": "4"}]
    assert [f["item"] for f in response["failed"]] == ["2", "4"]
    assert [r["sessions_purged"] for r in response["results"]] == [[first], [second]]
    assert "subj-secreto" not in json.dumps(response)


def test_a_record_without_sequence_fails_the_batch_after_the_others(
    container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant)
    records = [{"basura": True}, _record("5", tenant.value, session_id)]
    with pytest.raises(aws.PurgeIncompleteError):
        aws.gdpr_purge({"Records": records}, None)
    session = container.sessions.find(tenant, SessionId(session_id))
    assert session is None or session.state is SessionState.PURGED


def test_a_retained_file_is_reported_and_not_retried(
    container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant)
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(
        replace(session, state=SessionState.RETAINED, version=session.version + 1),
        expected_version=session.version,
    )

    response = aws.gdpr_purge({"Records": [_record("1", tenant.value, session_id)]}, None)

    assert response["batchItemFailures"] == [] and response["failed"] == []
    assert response["results"][0]["retained"] == [
        {"session_id": session_id, "code": "OG_RETENTION_ACTIVE", "purgeable_from": None}
    ]


def test_an_incomplete_purge_is_returned_for_retry(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    monkeypatch.setattr(aws, "_purge", lambda command: {"failed": ["s"]})
    response = aws.gdpr_purge({"Records": [_record("7", tenant.value, "a" * 32)]}, None)
    assert response["batchItemFailures"] == [{"itemIdentifier": "7"}]


def test_the_sweep_walks_the_configured_tenants(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    monkeypatch.setenv("OG_TENANT_IDS", f" {tenant.value} ")
    response = aws.gdpr_purge({"mode": "RETENTION_SWEEP", "source": "scheduler"}, None)
    body = json.loads(response["body"])
    assert [r["tenant_id"] for r in body["results"]] == [tenant.value]
    assert body["failed"] == []


@pytest.mark.parametrize("sessions", [[], ["sesion-secreta"]])
def test_the_sweep_raises_after_walking_every_tenant(
    monkeypatch: pytest.MonkeyPatch, sessions: list[str]
) -> None:
    seen: list[str] = []

    def purge(command: Any) -> dict[str, Any]:
        seen.append(command.tenant_id)
        if command.tenant_id == "uno":
            if not sessions:
                raise RuntimeError("detalle-secreto")
            return {"failed": sessions}
        return {"failed": []}

    monkeypatch.setattr(aws, "_purge", purge)
    monkeypatch.setenv("OG_TENANT_IDS", "uno,dos")
    with pytest.raises(aws.PurgeIncompleteError) as caught:
        aws.gdpr_purge({"mode": "RETENTION_SWEEP"}, None)
    assert seen == ["uno", "dos"]
    assert "1 de 2 inquilinos" in str(caught.value)
    assert f"{len(sessions)} sesiones" in str(caught.value)
    assert "secret" not in str(caught.value.to_dict())


def _sweep_with_problems(monkeypatch: pytest.MonkeyPatch, **broken: str) -> None:
    """Dos inquilinos; `broken` indica cuál deja sesiones (`failed`) o lanza (`raises`)."""

    def purge(command: Any) -> dict[str, Any]:
        problem = broken.get(command.tenant_id)
        if problem == "raises":
            raise RuntimeError("detalle-secreto")
        failed = ["s-1"] if problem == "failed" else []
        return {"tenant_id": command.tenant_id, "failed": failed}

    monkeypatch.setattr(aws, "_purge", purge)
    monkeypatch.setenv("OG_TENANT_IDS", "uno,dos")


@pytest.mark.parametrize(
    ("broken", "reported"),
    [({"uno": "failed", "dos": "failed"}, ["uno", "dos"]), ({"uno": "raises"}, ["dos"])],
)
def test_a_dry_run_sweep_delivers_its_report(
    monkeypatch: pytest.MonkeyPatch,
    log: io.StringIO,
    broken: dict[str, str],
    reported: list[str],
) -> None:
    _sweep_with_problems(monkeypatch, **broken)

    response = aws.gdpr_purge({"mode": "RETENTION_SWEEP", "dry_run": True}, None)

    body = json.loads(response["body"])
    assert response["statusCode"] == 200
    assert [r["tenant_id"] for r in body["results"]] == reported
    assert [f["tenant_id"] for f in body["failed"]] == list(broken)
    levels = [json.loads(line)["level"] for line in log.getvalue().splitlines()]
    assert levels and "ERROR" not in levels
    assert "detalle-secreto" not in log.getvalue() + response["body"]

    with pytest.raises(aws.PurgeIncompleteError):
        aws.gdpr_purge({"mode": "RETENTION_SWEEP"}, None)
    # El barrido real sigue avisando en ERROR: el nivel solo baja en simulacro.
    assert "ERROR" in [json.loads(line)["level"] for line in log.getvalue().splitlines()]


def test_a_dry_run_sweep_without_any_report_fails(
    monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    _sweep_with_problems(monkeypatch, uno="raises", dos="raises")

    with pytest.raises(aws.PurgeIncompleteError) as caught:
        aws.gdpr_purge({"mode": "RETENTION_SWEEP", "dry_run": True}, None)

    levels = [json.loads(line)["level"] for line in log.getvalue().splitlines()]
    assert "ERROR" not in levels
    assert "detalle-secreto" not in log.getvalue() + str(caught.value.to_dict())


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


def _outcome(**changes: Any) -> dict[str, Any]:
    return {
        "sessions_purged": ["a", "b"],
        "objects_deleted": 7,
        "retained": [],
        "failed": [],
        "key_shredded": False,
        "offboarding_error": None,
        **changes,
    }


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"offboarding_error": "OG_CONFIGURATION"}, "OG_CONFIGURATION"),
        ({"failed": ["c"]}, "OG_PURGE_INCOMPLETE"),
    ],
)
def test_an_incomplete_direct_purge_fails_with_its_counts(
    monkeypatch: pytest.MonkeyPatch,
    tenant: TenantId,
    log: io.StringIO,
    changes: dict[str, Any],
    code: str,
) -> None:
    monkeypatch.setattr(aws, "_purge", lambda command: _outcome(**changes))

    with pytest.raises(aws.PurgeIncompleteError) as caught:
        aws.gdpr_purge({"tenant_id": tenant.value}, None)

    pending = len(changes.get("failed", []))
    assert str(caught.value.message) == (
        f"la purga quedó sin completar ({code}): 2 sesiones purgadas, "
        f"7 objetos borrados, {pending} sin purgar"
    )
    fields = json.loads(log.getvalue().splitlines()[0])["fields"]
    assert fields == {
        "code": code,
        "sessions_purged": 2,
        "objects_deleted": 7,
        "retained": 0,
        "failed": pending,
        "key_shredded": False,
    }


def test_a_direct_dry_run_reports_what_it_could_not_purge(
    container: Container, tenant: TenantId
) -> None:
    broken, cancelled = _session(container, tenant), _session(container, tenant)
    old = datetime(2025, 1, 10, tzinfo=UTC)
    for session_id, changes in (
        (broken, {"state": SessionState.RETAINED, "attributes": {"relationship_ended_at": "x"}}),
        (cancelled, {}),
    ):
        session = container.sessions.get(tenant, SessionId(session_id))
        container.sessions.save(
            replace(session, created_at=old, version=session.version + 1, **changes)
        )

    response = aws.gdpr_purge({"tenant_id": tenant.value, "dry_run": True}, None)

    body = json.loads(response["body"])
    assert response["statusCode"] == 200 and body["dry_run"] is True
    assert body["failed"] == [broken] and body["sessions_purged"] == [cancelled]
    assert body["failure_reasons"] and "unnotified" in body


def test_every_failed_session_reaches_the_log(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId, log: io.StringIO
) -> None:
    failed = [f"{number:032x}" for number in range(45)]
    monkeypatch.setattr(aws, "_purge", lambda command: _outcome(failed=failed))

    with pytest.raises(aws.PurgeIncompleteError):
        aws.gdpr_purge({"tenant_id": tenant.value}, None)

    logged = [
        session_id
        for line in log.getvalue().splitlines()
        for session_id in json.loads(line)["fields"].get("session_ids", [])
    ]
    assert logged == failed


def test_a_failed_direct_purge_never_names_the_subject(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch, log: io.StringIO
) -> None:
    session_id = _session(container, tenant)
    session = container.sessions.get(tenant, SessionId(session_id))
    container.sessions.save(
        replace(session, external_ref="ref-secreta", version=session.version + 1)
    )

    def broken(tenant_id: TenantId, prefix: str) -> int:
        raise RuntimeError("almacén caído")

    monkeypatch.setattr(container.storage, "delete_prefix", broken)
    event = {"tenant_id": tenant.value, "session_id": session_id}
    with pytest.raises(RuntimeError):
        aws.gdpr_purge(event, None)

    with pytest.raises(aws.PurgeIncompleteError) as caught:
        aws.gdpr_purge(event, None)

    assert session_id in log.getvalue()
    for text in (str(caught.value.to_dict()), log.getvalue()):
        assert "subj-secreto" not in text and "ref-secreta" not in text


@pytest.mark.parametrize("name", ["shred_tenant_key", "dry_run"])
@pytest.mark.parametrize("value", ["false", "true", "", 0, 1, None, []])
def test_direct_flags_must_be_real_booleans(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId, name: str, value: Any
) -> None:
    monkeypatch.setattr(aws, "_purge", lambda command: pytest.fail("no debe purgar"))
    with pytest.raises(ValidationError):
        aws.gdpr_purge({"tenant_id": tenant.value, name: value}, None)


@pytest.mark.parametrize("value", ["", None, 0, False])
def test_an_empty_session_id_is_not_a_tenant_sweep(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId, value: Any
) -> None:
    monkeypatch.setattr(aws, "_purge", lambda command: pytest.fail("no debe purgar"))
    with pytest.raises(ValidationError):
        aws.gdpr_purge({"tenant_id": tenant.value, "session_id": value}, None)


def test_a_purge_without_the_permission_is_rejected(container: Container, tenant: TenantId) -> None:
    session_id = _session(container, tenant)
    with pytest.raises(AuthorizationError):
        aws.gdpr_purge(
            {"tenant_id": tenant.value, "session_id": session_id, "principal": "intruso"}, None
        )
    session = container.sessions.get(tenant, SessionId(session_id))
    assert session.state is SessionState.CANCELLED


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


@pytest.mark.parametrize(
    "source",
    [
        "TokenGeneration_Authentication",
        "TokenGeneration_HostedAuth",
        "TokenGeneration_RefreshTokens",
        "",
        None,
    ],
)
def test_only_client_credentials_gets_the_tenant_of_the_client(source: str | None) -> None:
    aws.set_tenant_of_client({"client-acme": "acme"}.get)
    event = {**_token_event("client-acme"), "triggerSource": source}
    with pytest.raises(aws.TenantNotAssignedError):
        aws.pre_token_generation(event, None)


def test_the_default_source_is_the_platform_configuration(container: Container) -> None:
    with pytest.raises(aws.TenantNotAssignedError):
        aws.pre_token_generation(_token_event("client-acme"), None)
    container.config._platform["cognito/clients/client-acme/tenant_id"] = "acme"  # type: ignore[attr-defined]
    assert aws.pre_token_generation(_token_event("client-acme"), None)["response"]


def test_the_jobs_do_not_need_a_bedrock_model(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    """Purga, barrido, pedido de borrado y vencimiento con el adaptador de Bedrock sin modelo."""
    assert Settings().bedrock_model_id == ""
    aws.reset_container(replace(container, llm=BedrockLlm(Settings())))
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    session_id = _session(container, tenant)

    erasure = aws.gdpr_purge({"Records": [_record("1", tenant.value, session_id)]}, None)
    assert erasure["batchItemFailures"] == []
    assert erasure["results"][0]["sessions_purged"] == [session_id]

    sweep = json.loads(aws.gdpr_purge({"mode": "RETENTION_SWEEP"}, None)["body"])
    assert sweep["failed"] == []
    direct = aws.gdpr_purge({"tenant_id": tenant.value, "dry_run": True}, None)
    assert json.loads(direct["body"])["failed"] == []
    assert aws.expire_sessions({"mode": "EXPIRY_SWEEP"}, None)["statusCode"] == 200
