"""Una revisión humana simultánea con una purga no revive la sesión."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.application import (
    AssignCaseCommand,
    HandleManualReview,
    PurgeCommand,
    PurgeTenantData,
    ResolveCaseCommand,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import EventType, SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConcurrencyError


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    made = _Client(container, tenant)
    made.document("DOC_FRONT")
    return made


def _to_review(client: _Client) -> str:
    session = client.session()
    client.c.sessions.save(
        session.transition_to(SessionState.PROCESSING).transition_to(SessionState.PENDING_REVIEW),
        expected_version=session.version,
    )
    case = client.c.human_review.open_case(
        client.tenant, SessionId(client.session_id), reasons=["R1"]
    )
    return case.case_id


def _purge(client: _Client) -> None:
    result = PurgeTenantData(client.c).execute(
        PurgeCommand(
            tenant_id=client.tenant.value, principal=PRINCIPAL, session_id=client.session_id
        )
    )
    assert result.failed == ()


class _PurgeAfterRead:
    """Repositorio que ejecuta la purga justo después de la primera lectura."""

    def __init__(self, real: Any, hook: Callable[[], None]) -> None:
        self.real = real
        self.hook: Callable[[], None] | None = hook

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def _read(self, name: str, *args: Any) -> Any:
        found = getattr(self.real, name)(*args)
        if self.hook is not None:
            hook, self.hook = self.hook, None
            hook()
        return found

    def get(self, *args: Any) -> Any:
        return self._read("get", *args)

    def find(self, *args: Any) -> Any:
        return self._read("find", *args)


@pytest.mark.parametrize("action", ["assign", "resolve"])
def test_a_purge_between_the_read_and_the_save_wins(client: _Client, action: str) -> None:
    case_id = _to_review(client)
    if action == "resolve":
        HandleManualReview(client.c).assign_next(
            AssignCaseCommand(tenant_id=client.tenant.value, reviewer="ana", principal=PRINCIPAL)
        )
    real = client.c.sessions
    object.__setattr__(client.c, "sessions", _PurgeAfterRead(real, lambda: _purge(client)))
    review = HandleManualReview(client.c)
    try:
        with pytest.raises(ConcurrencyError):
            if action == "assign":
                review.assign_next(
                    AssignCaseCommand(
                        tenant_id=client.tenant.value, reviewer="ana", principal=PRINCIPAL
                    )
                )
            else:
                review.resolve(
                    ResolveCaseCommand(
                        tenant_id=client.tenant.value,
                        case_id=case_id,
                        reviewer="ana",
                        outcome="APPROVED",
                        principal=PRINCIPAL,
                    )
                )
    finally:
        object.__setattr__(client.c, "sessions", real)

    marker = client.session()
    assert marker.state is SessionState.PURGED
    assert marker.artifacts == () and marker.evidences == ()
    assert "document_image" not in marker.attributes
    trail = real.audit_trail(client.tenant, SessionId(client.session_id))
    assert trail[-1].event_type is EventType.PURGE_COMPLETED
