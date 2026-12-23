"""Solo decide quien tiene el caso asignado, y nada se guarda si la cola lo va a rechazar."""

from __future__ import annotations

from typing import Any

import pytest
from test_aws_tenant_state import _Table, table  # noqa: F401 - `table` es una fixture
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.adapters.aws.human_review import DynamoDbHumanReview
from onboarding_generico.application import (
    AssignCaseCommand,
    HandleManualReview,
    ResolveCaseCommand,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConcurrencyError, DomainError


@pytest.fixture(params=["memoria", "dynamodb"])
def client(
    request: pytest.FixtureRequest,
    container: Container,
    tenant: TenantId,
    flow_spec_document: dict[str, Any],
) -> _Client:
    if request.param == "dynamodb":
        request.getfixturevalue("table")
        object.__setattr__(container, "human_review", DynamoDbHumanReview(Settings()))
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


def _assign(client: _Client, reviewer: str) -> None:
    HandleManualReview(client.c).assign_next(
        AssignCaseCommand(tenant_id=client.tenant.value, reviewer=reviewer, principal=PRINCIPAL)
    )


def _resolve(client: _Client, case_id: str, reviewer: str) -> Any:
    return HandleManualReview(client.c).resolve(
        ResolveCaseCommand(
            tenant_id=client.tenant.value,
            case_id=case_id,
            reviewer=reviewer,
            outcome="APPROVED",
            principal=PRINCIPAL,
        )
    )


@pytest.mark.parametrize("assignee", [None, "bea"])
def test_resolving_an_unassigned_or_foreign_case_writes_nothing(
    client: _Client, assignee: str | None
) -> None:
    case_id = _to_review(client)
    if assignee:
        _assign(client, assignee)
    before = client.session()
    trail = client.c.sessions.audit_trail(client.tenant, SessionId(client.session_id))

    with pytest.raises(DomainError):
        _resolve(client, case_id, "ana")

    assert client.session() == before
    assert client.c.sessions.audit_trail(client.tenant, SessionId(client.session_id)) == trail
    case = client.c.human_review.get_case(client.tenant, case_id)
    assert case is not None and case.assigned_to == assignee and case.state != "RESOLVED"


@pytest.mark.parametrize(
    ("error", "surfaces"), [(ConcurrencyError("c"), True), (RuntimeError("red"), False)]
)
def test_only_a_technical_failure_to_close_the_case_is_tolerated(
    client: _Client, error: Exception, surfaces: bool
) -> None:
    case_id = _to_review(client)
    _assign(client, "ana")
    real = client.c.human_review

    class _Failing:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def resolve(self, *args: Any, **kwargs: Any) -> Any:
            raise error

    object.__setattr__(client.c, "human_review", _Failing())
    if surfaces:
        with pytest.raises(ConcurrencyError):
            _resolve(client, case_id, "ana")
    else:
        assert _resolve(client, case_id, "ana").session_state == str(SessionState.RETAINED)


@pytest.mark.parametrize(
    ("after_reads", "error"), [(0, DomainError), (2, ConcurrencyError)], ids=["antes", "durante"]
)
def test_the_previous_reviewer_cannot_decide_a_reassigned_case(
    client: _Client, after_reads: int, error: type[Exception]
) -> None:
    """La sesión ya está `IN_REVIEW`: la reasignación llega antes de resolver o a la mitad."""
    case_id = _to_review(client)
    _assign(client, "ana")
    real = client.c.human_review
    reads: list[None] = []

    def reassign() -> None:
        real.release_case(client.tenant, case_id)
        _assign(client, "bea")

    class _Reassigning:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def get_case(self, *args: Any) -> Any:
            found = real.get_case(*args)
            reads.append(None)
            if len(reads) == after_reads:
                reassign()
            return found

    if after_reads:
        object.__setattr__(client.c, "human_review", _Reassigning())
    else:
        reassign()

    with pytest.raises(error):
        _resolve(client, case_id, "ana")

    assert client.session().state is SessionState.IN_REVIEW
    case = real.get_case(client.tenant, case_id)
    assert case is not None and (case.state, case.assigned_to) == ("IN_REVIEW", "bea")
