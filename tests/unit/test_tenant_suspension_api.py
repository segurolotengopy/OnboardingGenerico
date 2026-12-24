"""Un comercio suspendido no puede tramitar nada por la API de ninguna de las dos nubes."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from test_handlers_identity import VERIFIER, _auth, _gcp
from test_record_relationship_end import ENDED, SUBJECT, _add
from test_relationship_end_api import _aws_call

from onboarding_generico.application.expire_stale_sessions import expire_tenants
from onboarding_generico.application.purge_tenant_data import PurgeCommand, PurgeTenantData
from onboarding_generico.application.tenant_state import (
    OFFBOARDING_SCOPE,
    assert_tenant_operational,
)
from onboarding_generico.container import Container
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import TenantSuspendedError
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp

pytest.importorskip("fastapi")

PRINCIPAL = "svc-comercio"
_SHA = "a" * 64

#: Ruta (sin `/v1`) y cuerpo completo de cada operación de trámite o de revisión.
OPERATIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "start": (
        "/sessions",
        {"subject_ref": "s-1", "country": "MX", "document_type": "national_id"},
    ),
    "upload": ("/sessions/{session}/uploads", {"slot": "doc_front"}),
    "document": (
        "/sessions/{session}/artifacts",
        {"slot": "doc_front", "object_key": "k", "sha256": _SHA},
    ),
    "liveness": ("/sessions/{session}/liveness", {}),
    "selfie": ("/sessions/{session}/selfie", {"object_key": "k", "sha256": _SHA}),
    "decide": ("/sessions/{session}/decision", {}),
    "review_next": ("/reviews:next", {}),
    "review_resolve": ("/reviews:resolve", {"case_id": "c-1", "outcome": "APPROVED"}),
}


@pytest.fixture(autouse=True)
def _wire(container: Container, tenant: TenantId) -> Iterator[None]:
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    aws.reset_container(container)
    aws.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    gcp.reset_container(container)
    gcp.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    yield
    aws.reset_container(None)
    gcp.reset_container(None)


def _call(cloud: str, path: str, body: Any, tenant: TenantId) -> tuple[int, dict[str, Any]]:
    if cloud == "aws":
        return _aws_call(body, tenant, PRINCIPAL, path=path)
    return _gcp(f"/v1{path}", body, _auth(tenant, PRINCIPAL))


def _set_active(container: Container, tenant: TenantId, active: object) -> None:
    container.config.register_tenant(tenant, {"active": active})  # type: ignore[attr-defined]


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("operation", OPERATIONS)
def test_every_operation_of_a_suspended_tenant_is_rejected(
    container: Container, tenant: TenantId, cloud: str, operation: str
) -> None:
    session_id = _add(container, tenant, 1)
    before = container.sessions.get(tenant, session_id)
    path, body = OPERATIONS[operation]
    _set_active(container, tenant, False)

    status, payload = _call(cloud, path.format(session=session_id.value), body, tenant)

    assert (status, payload["error"]["code"]) == (403, "OG_TENANT_SUSPENDED"), payload
    assert container.sessions.get(tenant, session_id) == before


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_the_relationship_notice_stays_open_for_a_suspended_tenant(
    container: Container, tenant: TenantId, cloud: str
) -> None:
    _add(container, tenant, 1)
    _set_active(container, tenant, False)
    body = {"subject_ref": SUBJECT, "ended_at": ENDED.isoformat()}

    status, payload = _call(cloud, "/subjects:relationship-ended", body, tenant)

    assert status == 200, payload


def test_the_purge_and_the_expiry_stay_open_for_a_suspended_tenant(
    container: Container, tenant: TenantId
) -> None:
    container.authorization.grant("svc-gdpr", tenant, {"tenant:purge"})  # type: ignore[attr-defined]
    _set_active(container, tenant, False)

    result = PurgeTenantData(container).execute(PurgeCommand(tenant_id=tenant.value))

    assert result.failed == ()
    assert expire_tenants(container, (tenant.value,))


@pytest.mark.parametrize(
    ("active", "status", "operational"),
    [
        (True, None, True),
        (True, "pending", True),
        (True, "closing", False),
        (True, "completed", False),
        (False, None, False),
        ("false", None, False),
    ],
)
def test_the_tenant_state_rejects_suspended_closing_and_completed(
    container: Container,
    tenant: TenantId,
    active: object,
    status: str | None,
    operational: bool,
) -> None:
    _set_active(container, tenant, active)
    if status:
        container.idempotency.record_result(
            tenant, OFFBOARDING_SCOPE, tenant.value, {"status": status}
        )

    if operational:
        assert_tenant_operational(container, tenant)
    else:
        with pytest.raises(TenantSuspendedError):
            assert_tenant_operational(container, tenant)
