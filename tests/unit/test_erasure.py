"""Supresión de un alta sin decisión: se cancela y se purga en el mismo acto."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.application import PurgeCommand, PurgeTenantData
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import EventType, SessionState
from onboarding_generico.domain.events import AuditChain
from onboarding_generico.domain.session import UNDECIDED_STATES
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.ports.repository import CLAIMS_SCOPE


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    made = _Client(container, tenant)
    made.document("DOC_FRONT")
    return made


def _force(client: _Client, state: SessionState) -> None:
    session = client.session()
    client.c.sessions.save(
        replace(session, state=state, version=session.version + 1),
        expected_version=session.version,
    )


@pytest.mark.parametrize("by_tenant", [False, True])
@pytest.mark.parametrize("state", UNDECIDED_STATES)
def test_an_undecided_session_is_cancelled_and_purged(
    client: _Client, state: SessionState, by_tenant: bool
) -> None:
    session_id = SessionId(client.session_id)
    client.c.human_review.open_case(client.tenant, session_id, reasons=["R1"])
    photo = client.session().document_image
    assert photo is not None
    _force(client, state)

    result = PurgeTenantData(client.c).execute(
        PurgeCommand(
            tenant_id=client.tenant.value,
            principal=PRINCIPAL,
            session_id=None if by_tenant else client.session_id,
            shred_tenant_key=by_tenant,
        )
    )

    assert result.failed == ()
    assert result.sessions_purged == (client.session_id,)
    marker = client.session()
    assert marker.state is SessionState.PURGED
    assert marker.artifacts == () and marker.evidences == ()
    assert not client.c.storage.exists(client.tenant, photo)
    assert client.c.idempotency.result_for(client.tenant, CLAIMS_SCOPE, client.session_id) == {
        "encrypted": None
    }
    assert sum(client.c.human_review.pending_count(client.tenant).values()) == 0
    trail = client.c.sessions.audit_trail(client.tenant, session_id)
    AuditChain(client.tenant.value, client.session_id, trail).verify()
    changed = [e for e in trail if e.event_type is EventType.SESSION_STATE_CHANGED]
    assert changed[-1].attributes["state"] == str(SessionState.CANCELLED)
    assert changed[-1].attributes["reason"] == "erasure_requested"


def test_the_retention_sweep_leaves_live_sessions_alone(client: _Client) -> None:
    result = PurgeTenantData(client.c).execute(
        PurgeCommand(tenant_id=client.tenant.value, principal=PRINCIPAL)
    )

    assert result.sessions_purged == ()
    assert client.session().state is not SessionState.PURGED
