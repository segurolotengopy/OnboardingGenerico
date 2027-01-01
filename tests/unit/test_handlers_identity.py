"""La identidad de la petición sale del autorizador o del token, nunca del cuerpo.

Y el identificador de sesión sale de la ruta, nunca del cuerpo.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
from gcp_identity_support import StubVerifier

from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConfigurationError, ValidationError
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.observability import configure_logging

PRINCIPAL = "svc-requester"
VERIFIER = StubVerifier()


def _auth(tenant: TenantId, principal: str = PRINCIPAL) -> dict[str, str]:
    return {"authorization": f"Bearer {VERIFIER.issue(tenant.value, principal)}"}


@pytest.fixture(autouse=True)
def _inject_container(container: Container) -> Iterator[None]:
    aws.reset_container(container)
    gcp.reset_container(container)
    gcp.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _aws(
    method: str,
    path: str,
    body: dict[str, Any],
    authorizer: dict[str, str] | None,
) -> tuple[int, dict[str, Any]]:
    event: dict[str, Any] = {"httpMethod": method, "path": path, "body": json.dumps(body)}
    if authorizer is not None:
        event["requestContext"] = {"authorizer": authorizer}
    response = aws.api_sessions(event, None)
    return int(response["statusCode"]), json.loads(response["body"])


def _gcp(
    path: str, body: dict[str, Any], headers: dict[str, str], *, method: str = "POST"
) -> tuple[int, dict[str, Any]]:
    app = gcp.create_app()
    payload = json.dumps(body).encode()
    raw_headers = [(b"content-type", b"application/json")] + [
        (k.encode(), v.encode()) for k, v in headers.items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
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

    # Un error interno no capturado: Starlette responde 500 y vuelve a lanzarlo.
    with contextlib.suppress(KeyError):
        asyncio.run(run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    try:
        return int(status), json.loads(raw)
    except ValueError:
        return int(status), {"raw": raw.decode()}


def _new_session(container: Container, tenant: TenantId, subject: str) -> str:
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


_CREATE_BODY = {
    "subject_ref": "subj-x",
    "country": "MX",
    "document_type": "INE_2019",
}


@pytest.mark.parametrize("authorizer", [None, {}, {"tenant_id": "acme"}, {"principal": PRINCIPAL}])
def test_aws_without_authorizer_identity_is_a_401(
    authorizer: dict[str, str] | None, container: Container, tenant: TenantId
) -> None:
    """El cuerpo trae inquilino y principal válidos, pero no cuentan."""
    body = {**_CREATE_BODY, "tenant_id": tenant.value, "principal": PRINCIPAL}
    status, payload = _aws("POST", "/v1/sessions", body, authorizer)
    assert status == 401
    assert payload["error"]["code"] == "OG_UNAUTHORIZED"
    assert container.sessions.list_by_state(tenant, _first_state(), limit=10) == ()


def _first_state() -> Any:
    return SessionState.CREATED


def test_aws_authorizer_identity_still_works(container: Container, tenant: TenantId) -> None:
    status, payload = _aws(
        "POST",
        "/v1/sessions",
        _CREATE_BODY,
        {"tenant_id": tenant.value, "principal": PRINCIPAL},
    )
    assert status == 201, payload


def test_aws_body_tenant_does_not_override_the_authorizer(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    body = {**_CREATE_BODY, "tenant_id": other_tenant.value}
    status, payload = _aws(
        "POST", "/v1/sessions", body, {"tenant_id": tenant.value, "principal": PRINCIPAL}
    )
    assert status == 201, payload
    container.sessions.get(tenant, SessionId(payload["session_id"]))


@pytest.mark.parametrize("suffix", ["decision", "selfie", "artifacts"])
def test_aws_session_id_in_the_body_has_no_effect(
    suffix: str, container: Container, tenant: TenantId
) -> None:
    target = _new_session(container, tenant, "subj-target")
    victim = _new_session(container, tenant, "subj-victim")
    before = container.sessions.get(tenant, SessionId(victim))
    trail_before = container.sessions.audit_trail(tenant, SessionId(victim))
    body = {
        "session_id": victim,
        "object_key": "sessions/none/SELFIE",
        "sha256": "0" * 64,
        "slot": "DOC_FRONT",
        "liveness_session_id": "x",
    }
    _aws(
        "POST",
        f"/v1/sessions/{target}/{suffix}",
        body,
        {"tenant_id": tenant.value, "principal": PRINCIPAL},
    )
    after = container.sessions.get(tenant, SessionId(victim))
    assert after.state == before.state
    assert after.version == before.version
    assert len(container.sessions.audit_trail(tenant, SessionId(victim))) == len(trail_before)


def test_aws_route_without_session_in_the_path_is_a_400(tenant: TenantId) -> None:
    status, payload = _aws(
        "POST", "/v1/decision", {}, {"tenant_id": tenant.value, "principal": PRINCIPAL}
    )
    assert status == 400
    assert payload["error"]["code"] == "OG_VALIDATION"


def test_gcp_without_a_token_is_a_401(container: Container, tenant: TenantId) -> None:
    body = {**_CREATE_BODY, "tenant_id": tenant.value, "principal": PRINCIPAL}
    status, payload = _gcp("/v1/sessions", body, {})
    assert status == 401
    assert payload["error"]["code"] == "OG_UNAUTHORIZED"


def test_gcp_body_identity_and_session_id_are_ignored(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    headers = _auth(tenant)
    status, payload = _gcp(
        "/v1/sessions", {**_CREATE_BODY, "tenant_id": other_tenant.value}, headers
    )
    assert status == 201, payload
    container.sessions.get(tenant, SessionId(payload["session_id"]))

    target = _new_session(container, tenant, "subj-target")
    victim = _new_session(container, tenant, "subj-victim")
    before = container.sessions.get(tenant, SessionId(victim))
    selfie = {"session_id": victim, "object_key": "k", "sha256": "0" * 64}
    _gcp(f"/v1/sessions/{target}/selfie", selfie, headers)
    after = container.sessions.get(tenant, SessionId(victim))
    assert (after.state, after.version) == (before.state, before.version)


def test_gcp_missing_required_field_is_a_400_without_the_body(
    container: Container, tenant: TenantId
) -> None:
    headers = _auth(tenant)
    session = _new_session(container, tenant, "subj-target")
    status, payload = _gcp(
        f"/v1/sessions/{session}/selfie", {"sha256": "secreto-del-cuerpo"}, headers
    )
    assert status == 400
    assert payload["error"]["code"] == "OG_VALIDATION"
    assert "object_key" in payload["error"]["message"]
    assert "secreto-del-cuerpo" not in json.dumps(payload)


def test_aws_and_gcp_missing_field_envelopes_match(container: Container, tenant: TenantId) -> None:
    session = _new_session(container, tenant, "subj-target")
    path = f"/v1/sessions/{session}/selfie"
    _, aws_payload = _aws(
        "POST", path, {"sha256": "x"}, {"tenant_id": tenant.value, "principal": PRINCIPAL}
    )
    _, gcp_payload = _gcp(path, {"sha256": "x"}, _auth(tenant))
    # GCP agrega `retryable` al objeto de error; el resto es idéntico.
    assert gcp_payload["error"].pop("retryable") is False
    assert aws_payload == gcp_payload


def test_gcp_internal_key_error_stays_a_500(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Un `KeyError` nacido dentro de un caso de uso es un error de programación."""

    def boom(self: Any, command: Any) -> Any:
        raise KeyError("campo-interno")

    monkeypatch.setattr(StartSession, "execute", boom)
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, _auth(tenant))
    assert status == 500
    assert "campo-interno" not in json.dumps(payload)


def _open_case(container: Container, tenant: TenantId) -> str:
    session = _new_session(container, tenant, "subj-review")
    case = container.human_review.open_case(tenant, SessionId(session), reasons=["TEST"])
    return case.case_id


def test_aws_reviewer_is_the_authenticated_principal_not_the_body(
    container: Container, tenant: TenantId
) -> None:
    case_id = _open_case(container, tenant)
    status, payload = _aws(
        "POST",
        "/v1/reviews:next",
        {"reviewer": "victima@ejemplo.com"},
        {"tenant_id": tenant.value, "principal": PRINCIPAL},
    )
    assert status == 200, payload
    assert payload["case_id"] == case_id
    assert payload["assigned_to"] == PRINCIPAL


def test_aws_non_assigned_reviewer_cannot_resolve_even_if_declared(
    container: Container, tenant: TenantId
) -> None:
    case_id = _open_case(container, tenant)
    _aws("POST", "/v1/reviews:next", {}, {"tenant_id": tenant.value, "principal": PRINCIPAL})
    container.authorization.grant("otro-revisor", tenant, "*")  # type: ignore[attr-defined]
    status, payload = _aws(
        "POST",
        "/v1/reviews:resolve",
        {"case_id": case_id, "reviewer": PRINCIPAL, "outcome": "APPROVED"},
        {"tenant_id": tenant.value, "principal": "otro-revisor"},
    )
    assert status == 409, payload
    assert payload["error"]["code"] == "OG_DOMAIN"
    case = container.human_review.get_case(tenant, case_id)
    assert case is not None and case.state != "RESOLVED"


def test_aws_empty_review_queue_is_a_204_without_a_body(
    container: Container, tenant: TenantId
) -> None:
    event = {
        "httpMethod": "POST",
        "path": "/v1/reviews:next",
        "body": "{}",
        "requestContext": {"authorizer": {"tenant_id": tenant.value, "principal": PRINCIPAL}},
    }
    response = aws.api_sessions(event, None)
    assert response["statusCode"] == 204
    assert response["body"] == ""


def test_gcp_ignores_forged_identity_headers(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    forged = {"x-og-tenant": other_tenant.value, "x-og-principal": PRINCIPAL}
    status, _ = _gcp("/v1/sessions", _CREATE_BODY, forged)
    assert status == 401
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, {**_auth(tenant), **forged})
    assert status == 201, payload
    container.sessions.get(tenant, SessionId(payload["session_id"]))


@pytest.mark.parametrize("header", ["authorization", "x-forwarded-authorization"])
def test_gcp_reads_the_token_from_either_header(header: str, tenant: TenantId) -> None:
    value = _auth(tenant)["authorization"]
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, {header: value})
    assert status == 201, payload


def test_gcp_the_forwarded_token_wins(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    headers = {
        "authorization": _auth(other_tenant)["authorization"],
        "x-forwarded-authorization": _auth(tenant)["authorization"],
    }
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, headers)
    assert status == 201, payload
    container.sessions.get(tenant, SessionId(payload["session_id"]))


@pytest.mark.parametrize("forwarded", ["Bearer desconocido", "", "Basic abc"])
def test_gcp_a_bad_forwarded_token_never_falls_back(forwarded: str, tenant: TenantId) -> None:
    headers = {**_auth(tenant), "x-forwarded-authorization": forwarded}
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, headers)
    assert status == 401
    assert payload == {"error": {"code": "OG_UNAUTHORIZED", "message": "no autenticado"}}


def test_gcp_without_identity_configuration_denies(tenant: TenantId) -> None:
    """El contenedor de prueba no trae emisor, audiencia ni JWKS."""
    headers = _auth(tenant)
    gcp.reset_token_verifier(None)
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, headers)
    assert status == 401
    assert payload == {"error": {"code": "OG_UNAUTHORIZED", "message": "no autenticado"}}


def test_gcp_healthz_needs_no_token() -> None:
    status, payload = _gcp("/healthz", {}, {}, method="GET")
    assert status == 200
    assert payload["status"] == "ok"


def test_gcp_reviewer_is_the_token_principal_not_the_body(
    container: Container, tenant: TenantId
) -> None:
    case_id = _open_case(container, tenant)
    status, payload = _gcp("/v1/reviews:next", {"reviewer": "victima"}, _auth(tenant))
    assert status == 200, payload
    assert payload["case_id"] == case_id
    assert payload["assigned_to"] == PRINCIPAL

    container.authorization.grant("otro-revisor", tenant, "*")  # type: ignore[attr-defined]
    body = {"case_id": case_id, "reviewer": PRINCIPAL, "outcome": "APPROVED"}
    status, payload = _gcp("/v1/reviews:resolve", body, _auth(tenant, "otro-revisor"))
    assert status == 409, payload
    assert payload["error"]["code"] == "OG_DOMAIN"
    case = container.human_review.get_case(tenant, case_id)
    assert case is not None and case.state != "RESOLVED"


def test_gcp_review_resolution_matches_the_aws_shape(
    container: Container, tenant: TenantId
) -> None:
    session = _new_session(container, tenant, "subj-review-ok")
    current = container.sessions.get(tenant, SessionId(session))
    reviewable = replace(current, state=SessionState.PENDING_REVIEW, version=current.version + 1)
    container.sessions.save(reviewable, expected_version=current.version)
    case_id = container.human_review.open_case(tenant, SessionId(session), reasons=["T"]).case_id
    headers = _auth(tenant)
    _gcp("/v1/reviews:next", {}, headers)
    status, payload = _gcp("/v1/reviews:resolve", {"outcome": "APPROVED"}, headers)
    assert status == 400, payload
    assert "case_id" in payload["error"]["message"]
    status, payload = _gcp(
        "/v1/reviews:resolve", {"case_id": case_id, "outcome": "APPROVED"}, headers
    )
    assert status == 200, payload
    assert set(payload) == {"case_id", "session_id", "outcome", "session_state", "resumed"}
    assert payload["session_state"] == "RETAINED"


def test_gcp_empty_review_queue_is_a_204_without_a_body(tenant: TenantId) -> None:
    status, payload = _gcp("/v1/reviews:next", {}, _auth(tenant))
    assert status == 204
    assert payload == {"raw": ""}


@pytest.mark.parametrize("path", ["/v1/reviews:next", "/v1/reviews:resolve"])
def test_gcp_reviews_require_permission(path: str, tenant: TenantId) -> None:
    status, _ = _gcp(path, {"case_id": "c", "outcome": "APPROVED"}, _auth(tenant, "intruso"))
    assert status == 403


def _url_built_from_the_host_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """`request.url` como en las versiones de Starlette que no validan la cabecera `Host`."""
    requests = pytest.importorskip("starlette.requests")
    from starlette.datastructures import URL

    def url(self: Any) -> Any:
        return URL(f"http://{self.headers.get('host', 'test')}{self.scope['path']}")

    monkeypatch.setattr(requests.HTTPConnection, "url", property(url))


@pytest.mark.parametrize("host", ["x/healthz?", "x/healthz#"])
def test_gcp_the_host_header_does_not_open_the_health_exemption(
    host: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _url_built_from_the_host_header(monkeypatch)
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, {"host": host})
    assert status == 401, payload


def test_gcp_the_host_header_does_not_change_the_permission(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    _url_built_from_the_host_header(monkeypatch)
    container.authorization.grant("solo-alta", tenant, {"session:create"})  # type: ignore[attr-defined]
    headers = {**_auth(tenant, "solo-alta"), "host": "x/artifacts?"}
    status, payload = _gcp("/v1/sessions", _CREATE_BODY, headers)
    assert status == 201, payload


def test_gcp_healthz_does_not_reveal_the_adapters() -> None:
    _, payload = _gcp("/healthz", {}, {}, method="GET")
    assert payload == {"status": "ok"}


@pytest.mark.parametrize("missing", ["oidc_issuer", "oidc_audience", "oidc_jwks_uri"])
def test_gcp_does_not_start_without_identity_configuration(
    missing: str, container: Container
) -> None:
    values = {
        "oidc_issuer": "https://accounts.google.com",
        "oidc_audience": "onboarding-generico",
        "oidc_jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        missing: "",
    }
    settings = replace(
        container.settings,
        cloud_provider="gcp",
        gcp_project="p",
        firestore_platform_database="plataforma",
        **values,
    )
    gcp.reset_container(replace(container, settings=settings))
    with pytest.raises(ConfigurationError) as excinfo:
        gcp.create_app()
    assert excinfo.value.details["variable"] == f"OG_{missing.upper()}"


def test_gcp_in_memory_development_starts_without_identity_configuration() -> None:
    gcp.reset_token_verifier(None)
    assert gcp.create_app() is not None


def test_gcp_a_new_upload_target_is_a_201(container: Container, tenant: TenantId) -> None:
    session = _new_session(container, tenant, "subj-upload")
    status, payload = _gcp(f"/v1/sessions/{session}/uploads", {"slot": "DOC_FRONT"}, _auth(tenant))
    assert status == 201, payload
    assert payload["slot"] == "DOC_FRONT"
    assert payload["object_key"].startswith(f"sessions/{session}/DOC_FRONT-")


_BAD_CORRELATION_IDS = ["a" * 129, "uno\ndos", "con espacio", "persona@ejemplo", ""]


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")


def _create_with_correlation_id(cloud: str, tenant: TenantId, value: str) -> int:
    if cloud == "gcp":
        headers = {**_auth(tenant), "x-correlation-id": value}
        return _gcp("/v1/sessions", _CREATE_BODY, headers)[0]
    event = {
        "httpMethod": "POST",
        "path": "/v1/sessions",
        "body": json.dumps(_CREATE_BODY),
        "headers": {"X-Correlation-Id": value},
        "requestContext": {"authorizer": {"tenant_id": tenant.value, "principal": PRINCIPAL}},
    }
    return int(aws.api_sessions(event, None)["statusCode"])


def _logged_correlation_ids(log: io.StringIO) -> set[str]:
    return {json.loads(line)["correlation_id"] for line in log.getvalue().splitlines()}


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("value", _BAD_CORRELATION_IDS)
def test_an_invalid_correlation_header_is_replaced(
    cloud: str, value: str, container: Container, tenant: TenantId, log: io.StringIO
) -> None:
    assert _create_with_correlation_id(cloud, tenant, value) == 201
    (logged,) = _logged_correlation_ids(log)
    assert logged != value and len(logged) == 32 and int(logged, 16) >= 0


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_a_128_character_correlation_header_is_kept(
    cloud: str, container: Container, tenant: TenantId, log: io.StringIO
) -> None:
    assert _create_with_correlation_id(cloud, tenant, "c" * 128) == 201
    assert _logged_correlation_ids(log) == {"c" * 128}


_PERSONAL = "Juana Perez 4567890"


@pytest.mark.parametrize("suffix", ["artifacts", "selfie"])
@pytest.mark.parametrize(
    "size", [_PERSONAL, None, [_PERSONAL], {"v": _PERSONAL}, float("inf"), float("nan")]
)
def test_aws_a_malformed_size_is_a_400_that_does_not_repeat_it(
    suffix: str, size: Any, tenant: TenantId, log: io.StringIO
) -> None:
    body = {"slot": "DOC_FRONT", "object_key": "k", "sha256": "0" * 64, "size_bytes": size}
    status, payload = _aws(
        "POST",
        f"/v1/sessions/{'0' * 32}/{suffix}",
        body,
        {"tenant_id": tenant.value, "principal": PRINCIPAL},
    )
    assert status == 400, payload
    assert payload["error"]["code"] == "OG_VALIDATION"
    assert payload["error"]["details"] == {"field": "size_bytes"}
    assert _PERSONAL not in json.dumps(payload) + log.getvalue()


def _compose(tenant_id: Any) -> dict[str, Any]:
    """Invocación directa del compositor: el evento es el cuerpo."""
    return aws.composer(
        {"tenant_id": tenant_id, "country": "MX", "document_type": "INE_2019"}, None
    )


@pytest.mark.parametrize(
    "hostile", ["TENANT#acme", "ac/../me", " OR 1=1", "acme\n", "a" * 64, "", None]
)
def test_aws_composer_rejects_a_malformed_tenant_without_repeating_it(
    hostile: Any, log: io.StringIO
) -> None:
    with pytest.raises(ValidationError) as excinfo:
        _compose(hostile)
    assert excinfo.value.details == {"field": "tenant_id"}
    if hostile:
        assert hostile not in str(excinfo.value) + log.getvalue()


def test_aws_composer_still_answers_a_valid_tenant(tenant: TenantId) -> None:
    response = _compose(tenant.value)
    assert response["statusCode"] == 200
    assert json.loads(response["body"])["spec"]["version"] == "1.0.0"


@pytest.mark.parametrize("suffix", ["artifacts", "selfie"])
@pytest.mark.parametrize("size", [_PERSONAL, None, [_PERSONAL], {"v": _PERSONAL}])
def test_gcp_a_malformed_size_is_a_400_that_does_not_repeat_it(
    suffix: str, size: Any, tenant: TenantId, log: io.StringIO
) -> None:
    body = {"slot": "DOC_FRONT", "object_key": "k", "sha256": "0" * 64, "size_bytes": size}
    status, payload = _gcp(f"/v1/sessions/{'0' * 32}/{suffix}", body, _auth(tenant))
    assert status == 400, payload
    assert payload["error"]["code"] == "OG_VALIDATION"
    assert _PERSONAL not in json.dumps(payload) + log.getvalue()


@pytest.mark.parametrize("name", ["country", "tier"])
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_free_text_in_the_new_session_body_never_reaches_the_log(
    cloud: str, name: str, container: Container, tenant: TenantId, log: io.StringIO
) -> None:
    body = {**_CREATE_BODY, name: _PERSONAL}
    if cloud == "gcp":
        status, payload = _gcp("/v1/sessions", body, _auth(tenant))
    else:
        status, payload = _aws(
            "POST", "/v1/sessions", body, {"tenant_id": tenant.value, "principal": PRINCIPAL}
        )
    assert status == 400, payload
    assert payload["error"]["details"] == {"field": name}
    assert _PERSONAL not in json.dumps(payload) + log.getvalue()
    assert _PERSONAL not in repr(container.telemetry._counters)  # type: ignore[attr-defined]
