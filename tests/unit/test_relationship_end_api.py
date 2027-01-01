"""El aviso de fin de relación por la API de las dos nubes: tabla de casos, permisos y rutas."""

from __future__ import annotations

import dataclasses
import io
import json
import logging
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_handlers_identity import VERIFIER, _auth, _gcp
from test_record_relationship_end import CREATED, ENDED, SUBJECT, _add, _snapshot

from onboarding_generico.application import purge_tenant_data
from onboarding_generico.application.purge_tenant_data import PurgeCommand, PurgeTenantData
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import EventType, SessionState
from onboarding_generico.domain.events import verify_chain
from onboarding_generico.domain.retention import RetentionPolicy
from onboarding_generico.domain.session import OnboardingSession
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConcurrencyError
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.observability import configure_logging

pytest.importorskip("fastapi")

PRINCIPAL = "svc-comercio"
PATH = "/v1/subjects:relationship-ended"
NOTICE = {"subject_ref": SUBJECT, "ended_at": ENDED.isoformat()}

#: `(cuerpo, inquilino, principal)` -> `(estado, respuesta)`.
Call = Callable[..., tuple[int, dict[str, Any]]]


@pytest.fixture(autouse=True)
def _wire(container: Container, tenant: TenantId) -> Iterator[None]:
    container.authorization.grant(PRINCIPAL, tenant, {"subjects:lifecycle"})  # type: ignore[attr-defined]
    aws.reset_container(container)
    aws.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    gcp.reset_container(container)
    gcp.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _aws_raw(
    raw: str | None,
    tenant: TenantId,
    principal: str = PRINCIPAL,
    *,
    path: str = "/subjects:relationship-ended",
    method: str = "POST",
) -> tuple[int, dict[str, Any]]:
    event = {
        "httpMethod": method,
        "path": path,
        "body": raw,
        "requestContext": {"authorizer": {"tenant_id": tenant.value, "principal": principal}},
    }
    response = aws.api_sessions(event, None)
    return int(response["statusCode"]), json.loads(response["body"])


def _aws_call(
    body: Any, tenant: TenantId, principal: str = PRINCIPAL, **route: Any
) -> tuple[int, dict[str, Any]]:
    return _aws_raw(json.dumps(body), tenant, principal, **route)


def _gcp_call(
    body: Any, tenant: TenantId, principal: str = PRINCIPAL
) -> tuple[int, dict[str, Any]]:
    return _gcp(PATH, body, _auth(tenant, principal))


@pytest.fixture(params=[_aws_call, _gcp_call], ids=["aws", "gcp"])
def call(request: pytest.FixtureRequest) -> Call:
    chosen: Call = request.param
    return chosen


def _ids(*sessions: SessionId) -> list[str]:
    return [session.value for session in sessions]


@pytest.mark.parametrize(
    "body",
    [
        {**NOTICE, "ended_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
        {**NOTICE, "ended_at": "2026-03-01T12:00:00"},
        {**NOTICE, "ended_at": "ayer"},
        {**NOTICE, "ended_at": 20260301},
        {**NOTICE, "ended_at": None},
        {**NOTICE, "subject_ref": ""},
        {**NOTICE, "subject_ref": "x" * 129},
        {**NOTICE, "subject_ref": 7},
        {**NOTICE, "subject_ref": [SUBJECT]},
        {"ended_at": ENDED.isoformat()},
        {"subject_ref": SUBJECT},
        [SUBJECT],
        SUBJECT,
        None,
        {**NOTICE, "extra": "x" * 5_000},
    ],
)
def test_an_invalid_notice_is_a_400_and_writes_nothing(
    call: Call, container: Container, tenant: TenantId, body: Any
) -> None:
    session_id = _add(container, tenant, 1)
    before = _snapshot(container, tenant, session_id)

    status, payload = call(body, tenant)

    assert status == 400, payload
    assert payload["error"]["code"] == "OG_VALIDATION"
    assert SUBJECT not in json.dumps(payload)
    assert _snapshot(container, tenant, session_id) == before


@pytest.mark.parametrize("raw", [None, "", "{", f'"{SUBJECT}', "[" * 4_000])
def test_aws_answers_400_to_a_body_that_is_not_json(
    container: Container, tenant: TenantId, raw: str | None
) -> None:
    status, payload = _aws_raw(raw, tenant)

    assert (status, payload["error"]["code"]) == (400, "OG_VALIDATION")
    assert SUBJECT not in json.dumps(payload)


@pytest.mark.parametrize("regulated", [True, False])
def test_an_old_notice_never_shortens_the_current_relationship(
    call: Call,
    container: Container,
    tenant: TenantId,
    monkeypatch: pytest.MonkeyPatch,
    regulated: bool,
) -> None:
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {"jurisdiction": "MX", "retention": {"regulated_entity": regulated}}
    )
    container.authorization.grant("svc-gdpr", tenant, {"tenant:purge"})  # type: ignore[attr-defined]
    session_id = _add(container, tenant, 1)
    before = _snapshot(container, tenant, session_id)
    old = (CREATED - timedelta(days=730)).isoformat()

    for _ in range(2):
        status, payload = call({**NOTICE, "ended_at": old}, tenant)
        assert status == 200, payload
        assert payload == {
            "updated": [],
            "unchanged": [],
            "undecided": [],
            "later_relationship": _ids(session_id),
            "unreadable": [],
        }

    assert _snapshot(container, tenant, session_id) == before
    session = container.sessions.get(tenant, session_id)
    policy = RetentionPolicy.from_config(container.config.get_tenant_config(tenant))
    assert policy.purgeable_from(session.created_at, session.relationship_ended_at) is None
    later = CREATED + timedelta(days=400)
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: later)
    swept = PurgeTenantData(container).execute(PurgeCommand(tenant_id=tenant.value))
    assert swept.sessions_purged == () and swept.failed == ()
    assert swept.unnotified == (session_id.value,)
    assert _snapshot(container, tenant, session_id) == before


def test_the_notice_marks_the_decided_files_and_lists_the_rest(
    call: Call, container: Container, tenant: TenantId
) -> None:
    decided = _add(container, tenant, 1)
    undecided = _add(container, tenant, 2, SessionState.CREATED)
    claimed = _add(container, tenant, 3)
    reserved = container.sessions.get(tenant, claimed).claim_for_purge()
    container.sessions.save(reserved, expected_version=1)

    status, payload = call(NOTICE, tenant)

    assert status == 200, payload
    assert payload == {
        "updated": _ids(decided),
        "unchanged": _ids(claimed),
        "undecided": _ids(undecided),
        "later_relationship": [],
        "unreadable": [],
    }


def test_the_same_date_is_a_200_that_writes_nothing(
    call: Call, container: Container, tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    call(NOTICE, tenant)
    before = _snapshot(container, tenant, session_id)

    status, payload = call(NOTICE, tenant)

    assert status == 200, payload
    assert payload == {
        "updated": [],
        "unchanged": _ids(session_id),
        "undecided": [],
        "later_relationship": [],
        "unreadable": [],
    }
    assert _snapshot(container, tenant, session_id) == before


def test_an_unreadable_date_is_a_200_that_leaves_it_alone(
    call: Call, container: Container, tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    session = container.sessions.get(tenant, session_id)
    container.sessions.save(
        dataclasses.replace(session, attributes={"relationship_ended_at": "fecha-rota"})
    )
    before = _snapshot(container, tenant, session_id)

    status, payload = call(NOTICE, tenant)

    assert status == 200, payload
    assert payload["updated"] == [] and payload["unreadable"] == _ids(session_id)
    assert _snapshot(container, tenant, session_id) == before


def test_a_later_date_updates_and_audits_the_previous_one(
    call: Call, container: Container, tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    call(NOTICE, tenant)
    later = ENDED + timedelta(days=30)

    status, payload = call({**NOTICE, "ended_at": later.isoformat()}, tenant)

    assert (status, payload["updated"]) == (200, _ids(session_id))
    ((session, trail),) = _snapshot(container, tenant, session_id)
    assert session.relationship_ended_at == later
    verify_chain(trail)
    assert trail[-1].event_type is EventType.RELATIONSHIP_ENDED
    assert trail[-1].attributes["previous_relationship_ended_at"] == ENDED.isoformat()
    assert SUBJECT not in str([event.as_dict() for event in trail])


def test_an_earlier_date_than_the_recorded_one_is_a_409(
    call: Call, container: Container, tenant: TenantId
) -> None:
    first = _add(container, tenant, 1)
    call(NOTICE, tenant)
    second = _add(container, tenant, 2)
    before = _snapshot(container, tenant, first, second)

    earlier = (ENDED - timedelta(seconds=1)).isoformat()
    status, payload = call({**NOTICE, "ended_at": earlier}, tenant)

    assert (status, payload["error"]["code"]) == (409, "OG_DOMAIN")
    assert SUBJECT not in json.dumps(payload)
    assert _snapshot(container, tenant, first, second) == before


def test_a_subject_without_files_is_a_404(call: Call, tenant: TenantId) -> None:
    status, payload = call(NOTICE, tenant)

    assert (status, payload["error"]["code"]) == (404, "OG_SUBJECT_NOT_FOUND")
    assert SUBJECT not in json.dumps(payload)


def test_a_partial_conflict_is_a_409_completed_by_repeating(
    call: Call, container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _add(container, tenant, 1)
    second = _add(container, tenant, 2)
    repository = type(container.sessions)
    save = repository.save_with_audit

    def _conflict(self: Any, session: OnboardingSession, *args: Any, **kwargs: Any) -> Any:
        if session.session_id == second:
            raise ConcurrencyError("otro escritor avanzó la versión")
        return save(self, session, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(repository, "save_with_audit", _conflict)
        status, payload = call(NOTICE, tenant)
    assert (status, payload["error"]["code"]) == (409, "OG_CONCURRENCY")

    status, payload = call(NOTICE, tenant)

    assert status == 200, payload
    assert (payload["updated"], payload["unchanged"]) == (_ids(second), _ids(first))


def test_a_client_without_the_action_is_a_403(
    call: Call, container: Container, tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    others = {"session:create", "session:read", "session:decide", "tenant:purge"}
    container.authorization.grant("otro", tenant, others)  # type: ignore[attr-defined]
    before = _snapshot(container, tenant, session_id)

    status, payload = call(NOTICE, tenant, "otro")

    assert status == 403, payload
    assert _snapshot(container, tenant, session_id) == before


def test_a_client_of_another_tenant_cannot_reach_the_files(
    call: Call, container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    session_id = _add(container, tenant, 1)
    container.authorization.grant("ajeno", other_tenant, {"subjects:lifecycle"})  # type: ignore[attr-defined]
    before = _snapshot(container, tenant, session_id)

    # Con su propio inquilino no encuentra al titular; con el ajeno no tiene permiso.
    assert call(NOTICE, other_tenant, "ajeno")[0] == 404
    assert call(NOTICE, tenant, "ajeno")[0] == 403
    assert _snapshot(container, tenant, session_id) == before


@pytest.mark.parametrize("path", ["/subjects:relationship-ended", PATH])
def test_the_aws_authorizer_asks_for_the_lifecycle_action(
    container: Container, tenant: TenantId, path: str
) -> None:
    container.authorization.grant("otro", tenant, {"session:read"})  # type: ignore[attr-defined]

    def _effect(principal: str) -> str:
        event = {"httpMethod": "POST", "path": path, "headers": _auth(tenant, principal)}
        policy = aws.lambda_authorizer(event, None)
        return str(policy["policyDocument"]["Statement"][0]["Effect"])

    assert _effect(PRINCIPAL) == "Allow"
    assert _effect("otro") == "Deny"


def test_aws_accepts_the_route_with_the_stage_prefix(
    container: Container, tenant: TenantId
) -> None:
    _add(container, tenant, 1)

    assert _aws_call(NOTICE, tenant, path=PATH)[0] == 200


_HOSTILE_PATHS = (
    f"{PATH}/",
    f"{PATH}/x",
    f"{PATH}x",
    f"{PATH}.json",
    f"{PATH}/sessions",
    f"{PATH}/decision",
    f"{PATH}/purge",
    f"/x{PATH}",
    "/v2/subjects:relationship-ended",
    f"/{PATH}",
    "/v1//subjects:relationship-ended",
    "/V1/SUBJECTS:RELATIONSHIP-ENDED",
    "/v1/Subjects:relationship-ended",
    "/v1/sessions/a:relationship-ended",
    "/v1/sessions/:relationship-ended/decision",
    "/v1/sessions/subjects:relationship-ended/selfie",
    "/v1/reviews:relationship-ended",
)


@pytest.mark.parametrize("path", _HOSTILE_PATHS)
def test_no_other_path_gets_the_action_or_records_the_end(
    container: Container, tenant: TenantId, path: str
) -> None:
    container.authorization.grant("todo", tenant, "*")  # type: ignore[attr-defined]
    session_id = _add(container, tenant, 1)
    before = _snapshot(container, tenant, session_id)

    assert aws._action_for("POST", path) != "subjects:lifecycle"
    assert gcp._action_for("POST", path) != "subjects:lifecycle"
    _aws_call(NOTICE, tenant, "todo", path=path)
    _gcp(path, NOTICE, _auth(tenant, "todo"))

    assert _snapshot(container, tenant, session_id) == before


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE", "post"])
def test_only_post_gets_the_action(method: str) -> None:
    assert aws._action_for(method, PATH) != "subjects:lifecycle"
    assert gcp._action_for(method, PATH) != "subjects:lifecycle"


def test_the_action_of_the_route_is_exactly_the_lifecycle_one() -> None:
    assert aws._action_for("POST", PATH) == "subjects:lifecycle"
    assert aws._action_for("POST", "/subjects:relationship-ended") == "subjects:lifecycle"
    assert gcp._action_for("POST", PATH) == "subjects:lifecycle"


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


def test_the_subject_never_reaches_logs_metrics_or_traces(
    call: Call,
    container: Container,
    tenant: TenantId,
    log: io.StringIO,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _add(container, tenant, 1)

    call(NOTICE, tenant)
    call({**NOTICE, "ended_at": CREATED.isoformat()}, tenant)
    call({**NOTICE, "ended_at": SUBJECT}, tenant)
    call({**NOTICE, "subject_ref": SUBJECT * 10}, tenant)
    call([SUBJECT], tenant)
    call(NOTICE, tenant, "sin-permiso")

    assert "fin de relación registrado" in log.getvalue()
    telemetry: Any = container.telemetry
    recorded = [getattr(telemetry, name) for name in type(telemetry).__slots__ if name != "_lock"]
    for text in (log.getvalue(), caplog.text, repr(recorded)):
        assert SUBJECT not in text


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_the_domain_error_line_names_the_merchant_and_the_correlation_id(
    cloud: str, tenant: TenantId, log: io.StringIO
) -> None:
    body = {**NOTICE, "ended_at": "fecha-invalida-xyz"}
    headers = {"x-correlation-id": "corr-de-la-peticion"}
    if cloud == "gcp":
        status, _ = _gcp(PATH, body, {**_auth(tenant, PRINCIPAL), **headers})
    else:
        event = {
            "httpMethod": "POST",
            "path": PATH,
            "body": json.dumps(body),
            "headers": headers,
            "requestContext": {"authorizer": {"tenant_id": tenant.value, "principal": PRINCIPAL}},
        }
        status = int(aws.api_sessions(event, None)["statusCode"])

    assert status == 400
    lines = [json.loads(line) for line in log.getvalue().splitlines()]
    (line,) = [entry for entry in lines if entry["message"] == "error de dominio"]
    assert line["tenant_id"] == tenant.value
    assert line["correlation_id"] == "corr-de-la-peticion"
    assert "fecha-invalida-xyz" not in log.getvalue()
    assert SUBJECT not in log.getvalue()
