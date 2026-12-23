"""Solo decide quien tiene el caso asignado, y nada se guarda si la cola lo va a rechazar."""

from __future__ import annotations

import threading
from typing import Any

import pytest
from test_aws_tenant_state import _Table, table  # noqa: F401 - `table` es una fixture
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.adapters.aws.human_review import DynamoDbHumanReview
from onboarding_generico.application import (
    AssignCaseCommand,
    HandleManualReview,
    PurgeCommand,
    PurgeTenantData,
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


class _Queue:
    """Cola que delega en la real y deja intervenir en una operación."""

    def __init__(self, real: Any, **overrides: Any) -> None:
        self.real = real
        self.__dict__.update(overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


def _assert_no_case_left(client: _Client) -> None:
    pending = client.c.human_review.pending_count(client.tenant)
    assert pending.get("PENDING_REVIEW", 0) == 0 and pending.get("IN_REVIEW", 0) == 0


@pytest.mark.parametrize("error", [ConcurrencyError("c"), DomainError("d")])
def test_a_rejected_closure_after_the_decision_discards_the_case(
    client: _Client, error: Exception
) -> None:
    case_id = _to_review(client)
    _assign(client, "ana")

    def reject(*args: Any, **kwargs: Any) -> Any:
        raise error

    object.__setattr__(client.c, "human_review", _Queue(client.c.human_review, resolve=reject))

    assert _resolve(client, case_id, "ana").session_state == str(SessionState.RETAINED)
    _assert_no_case_left(client)


def test_a_case_of_a_decided_session_is_not_handed_out(client: _Client) -> None:
    """Un fallo técnico al cerrar deja el caso abierto: la siguiente asignación lo descarta."""
    case_id = _to_review(client)
    _assign(client, "ana")
    real = client.c.human_review

    def down(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("red")

    object.__setattr__(client.c, "human_review", _Queue(real, resolve=down))
    assert _resolve(client, case_id, "ana").session_state == str(SessionState.RETAINED)
    object.__setattr__(client.c, "human_review", real)
    real.release_case(client.tenant, case_id)

    assert (
        HandleManualReview(client.c).assign_next(
            AssignCaseCommand(tenant_id=client.tenant.value, reviewer="bea", principal=PRINCIPAL)
        )
        is None
    )
    _assert_no_case_left(client)


def test_resolving_while_the_assignment_is_being_saved_leaves_no_case(client: _Client) -> None:
    """`next` asigna; `resolve` guarda antes que `next`, y cierra el caso después."""
    case_id = _to_review(client)
    sessions, queue = client.c.sessions, client.c.human_review
    decided, assignment_failed = threading.Event(), threading.Event()
    results: list[Any] = []

    def resolve_case(*args: Any, **kwargs: Any) -> Any:
        decided.set()
        assert assignment_failed.wait(10)
        return queue.resolve(*args, **kwargs)

    resolver = threading.Thread(
        target=lambda: results.append(_resolve(client, case_id, "ana").session_state)
    )

    def commit_after_the_decision(*args: Any, **kwargs: Any) -> Any:
        object.__setattr__(client.c, "sessions", sessions)
        resolver.start()
        assert decided.wait(10)
        return sessions.save_with_audit(*args, **kwargs)

    object.__setattr__(client.c, "human_review", _Queue(queue, resolve=resolve_case))
    object.__setattr__(
        client.c, "sessions", _Queue(sessions, save_with_audit=commit_after_the_decision)
    )

    with pytest.raises(ConcurrencyError):
        _assign(client, "ana")
    assignment_failed.set()
    resolver.join(10)

    assert results == [str(SessionState.RETAINED)]
    assert client.session().state is SessionState.RETAINED
    _assert_no_case_left(client)
    assert queue.next_case(client.tenant, "bea") is None


def test_a_purge_after_the_case_was_checked_wins(client: _Client) -> None:
    """Aquí solo la versión del guardado impide que la resolución reviva la sesión."""
    case_id = _to_review(client)
    _assign(client, "ana")
    real = client.c.human_review
    reads: list[None] = []

    def get_case(*args: Any) -> Any:
        found = real.get_case(*args)
        reads.append(None)
        if len(reads) == 2:
            PurgeTenantData(client.c).execute(
                PurgeCommand(
                    tenant_id=client.tenant.value,
                    principal=PRINCIPAL,
                    session_id=client.session_id,
                )
            )
        return found

    object.__setattr__(client.c, "human_review", _Queue(real, get_case=get_case))

    with pytest.raises(ConcurrencyError):
        _resolve(client, case_id, "ana")

    marker = client.session()
    assert marker.state is SessionState.PURGED
    assert marker.artifacts == () and marker.evidences == ()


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
