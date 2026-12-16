"""Pruebas de `POST /v1/sessions/{id}/liveness` en los handlers de AWS y de GCP.

Corren con el contenedor en memoria y sin SDK de nube. La aplicación FastAPI de
GCP se invoca directamente por ASGI porque `httpx` (que exige `TestClient`)
no es una dependencia del proyecto.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp

PRINCIPAL = "svc-requester"


@pytest.fixture(autouse=True)
def _inject_container(container: Container) -> Iterator[None]:
    aws.reset_container(container)
    gcp.reset_container(container)
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _new_session(container: Container, tenant: TenantId, subject: str = "subj-1") -> str:
    return (
        StartSession(container)
        .execute(
            StartSessionCommand(
                tenant_id=tenant.value,
                subject_ref=subject,
                country="MX",
                document_type="INE_2019",
                principal=PRINCIPAL,
            )
        )
        .session_id
    )


def _aws_call(
    path: str, tenant: str, principal: str = PRINCIPAL, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    event = {
        "httpMethod": "POST",
        "path": path,
        "body": json.dumps(body or {}),
        "requestContext": {"authorizer": {"tenant_id": tenant, "principal": principal}},
    }
    response = aws.api_sessions(event, None)
    return int(response["statusCode"]), json.loads(response["body"])


def _gcp_call(
    path: str, tenant: str, principal: str = PRINCIPAL, body: dict[str, Any] | None = None
) -> tuple[int, dict[str, Any]]:
    app = gcp.create_app()
    payload = json.dumps(body or {}).encode()
    headers = [
        (b"content-type", b"application/json"),
        (b"x-og-principal", principal.encode()),
        (b"x-og-tenant", tenant.encode()),
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    sent: list[dict[str, Any]] = []

    async def run() -> None:
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                await asyncio.sleep(3600)
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app(scope, receive, send)

    asyncio.run(run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(status), json.loads(raw)


CALLS = pytest.mark.parametrize("call", [_aws_call, _gcp_call], ids=["aws", "gcp"])


def _error_code(payload: dict[str, Any]) -> str:
    return str(payload["error"]["code"])


@CALLS
def test_happy_path_returns_ticket_and_binds_the_session(
    call: Any, container: Container, tenant: TenantId
) -> None:
    session_id = _new_session(container, tenant)
    status, body = call(f"/v1/sessions/{session_id}/liveness", tenant.value)
    assert status == 201
    assert body["session_id"] == session_id
    assert body["liveness_session_id"] and body["client_token"]
    assert body["expires_in_seconds"] > 0
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert stored.attributes["liveness"]["provider_session_id"] == body["liveness_session_id"]


@CALLS
def test_principal_without_permission_is_forbidden(
    call: Any, container: Container, tenant: TenantId
) -> None:
    session_id = _new_session(container, tenant)
    status, _ = call(f"/v1/sessions/{session_id}/liveness", tenant.value, principal="intruso")
    assert status == 403
    stored = container.sessions.get(tenant, SessionId(session_id))
    assert "liveness" not in stored.attributes


@CALLS
def test_session_of_another_tenant_is_rejected(
    call: Any, container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    foreign = _new_session(container, other_tenant)
    status, _ = call(f"/v1/sessions/{foreign}/liveness", tenant.value)
    assert status == 404
    stored = container.sessions.get(other_tenant, SessionId(foreign))
    assert "liveness" not in stored.attributes


@CALLS
def test_unknown_session_is_not_found(call: Any, tenant: TenantId) -> None:
    status, _ = call("/v1/sessions/" + "0" * 32 + "/liveness", tenant.value)
    assert status == 404


@CALLS
def test_full_flow_liveness_then_selfie_through_the_handler(
    call: Any, container: Container, tenant: TenantId
) -> None:
    session_id = _new_session(container, tenant)
    _, ticket = call(f"/v1/sessions/{session_id}/liveness", tenant.value)
    key = f"sessions/{session_id}/SELFIE"
    data = b"selfie"
    ref = container.storage.put(tenant, key, data, content_type="image/jpeg")
    container.liveness.script(ticket["liveness_session_id"], score=0.96, audited_image=ref)
    container.face_match.script(ref, ref, 0.93)
    body = {
        "session_id": session_id,
        "object_key": key,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "liveness_session_id": ticket["liveness_session_id"],
    }
    status, result = call(f"/v1/sessions/{session_id}/selfie", tenant.value, body=body)
    assert status == 200, result
    assert result["liveness"]["passed"] is True
    assert result["face_match"]["matched"] is True
    # El mismo id no se puede usar dos veces.
    status, _ = call(f"/v1/sessions/{session_id}/selfie", tenant.value, body=body)
    assert status == 400


@CALLS
def test_selfie_route_without_liveness_id_is_a_400(
    call: Any, container: Container, tenant: TenantId
) -> None:
    session_id = _new_session(container, tenant)
    key = f"sessions/{session_id}/SELFIE"
    data = b"selfie"
    container.storage.put(tenant, key, data, content_type="image/jpeg")
    body = {
        "session_id": session_id,
        "object_key": key,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
    }
    status, payload = call(f"/v1/sessions/{session_id}/selfie", tenant.value, body=body)
    assert status == 400, payload


@CALLS
def test_client_token_never_reaches_the_logs_or_the_audit_trail(
    call: Any, container: Container, tenant: TenantId, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = _new_session(container, tenant)
    with caplog.at_level(logging.DEBUG, logger="onboarding_generico"):
        _, ticket = call(f"/v1/sessions/{session_id}/liveness", tenant.value)
    token = ticket["client_token"]
    assert token
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert token not in logged
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    assert token not in str([event.attributes for event in trail])


@CALLS
def test_routes_with_request_do_not_answer_422(
    call: Any, container: Container, tenant: TenantId
) -> None:
    """En GCP, `request: Any` hacía que FastAPI exigiera un parámetro `request`."""
    session_id = _new_session(container, tenant)
    status, payload = call(f"/v1/sessions/{session_id}/decision", tenant.value)
    assert status != 422, payload
