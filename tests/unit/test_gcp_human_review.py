"""Cola de revisión en Firestore: los casos comunes y lo propio de las transacciones."""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from gcp_firestore_review_fake import ReviewFirestore, install
from test_flow_variants import PRINCIPAL, _Client

# La batería de revisión humana vive con las pruebas de contrato: se ejecuta aquí, sin copiarla,
# con la fixture `review` de este módulo.
sys.path.append(str(Path(__file__).resolve().parents[1] / "contract"))

from test_port_conformance import (
    test_review_a_case_is_resolved_once,
    test_review_a_released_case_changes_hands,
    test_review_an_assigned_case_is_not_handed_out_again,
    test_review_an_unassigned_case_cannot_be_resolved,
    test_review_an_unknown_case_is_rejected,
    test_review_another_tenant_cannot_see_or_touch_a_case,
    test_review_discarding_is_by_identifier_and_repeatable,
    test_review_only_the_assignee_resolves,
    test_review_the_queue_goes_by_priority_and_counts_by_state,
)

from onboarding_generico.adapters.gcp import human_review as gcp_review
from onboarding_generico.application import PurgeCommand, PurgeTenantData
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import DecisionOutcome, SessionState
from onboarding_generico.domain.value_objects import ObjectRef, SessionId, TenantId
from onboarding_generico.errors import (
    ConcurrencyError,
    DomainError,
    TenantIsolationError,
)

__all__ = [
    "test_review_a_case_is_resolved_once",
    "test_review_a_released_case_changes_hands",
    "test_review_an_assigned_case_is_not_handed_out_again",
    "test_review_an_unassigned_case_cannot_be_resolved",
    "test_review_an_unknown_case_is_rejected",
    "test_review_another_tenant_cannot_see_or_touch_a_case",
    "test_review_discarding_is_by_identifier_and_repeatable",
    "test_review_only_the_assignee_resolves",
    "test_review_the_queue_goes_by_priority_and_counts_by_state",
]

_ACME, _OTHER = TenantId("acme"), TenantId("otro")
_SESSION = SessionId("a" * 32)


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> ReviewFirestore:
    return install(monkeypatch, gcp_review)


@pytest.fixture
def review(db: ReviewFirestore) -> gcp_review.FirestoreHumanReview:
    return gcp_review.FirestoreHumanReview(Settings())


def _open(review: gcp_review.FirestoreHumanReview, priority: int = 50) -> str:
    return review.open_case(_ACME, _SESSION, reasons=["R1"], priority=priority).case_id


def _resolve(review: gcp_review.FirestoreHumanReview, case_id: str, reviewer: str) -> Any:
    return review.resolve(_ACME, case_id, outcome=DecisionOutcome.APPROVED, reviewer=reviewer)


def test_the_configured_database_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, str]] = []
    fake = ReviewFirestore()
    monkeypatch.setattr(
        gcp_review,
        "firestore_client",
        lambda project, database: asked.append((project, database)) or fake,
    )
    settings = Settings(gcp_project="p", firestore_database="og")
    assert gcp_review.FirestoreHumanReview(settings).get_case(_ACME, "rev-x") is None
    assert asked == [("p", "og")]


def test_the_case_survives_a_round_trip_under_its_tenant(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore
) -> None:
    ref = ObjectRef.build(scheme="gs", bucket="b", key="k", sha256="0" * 64, size_bytes=1)
    opened = review.open_case(
        _ACME, _SESSION, reasons=["R1"], resume_token="t", artifacts=[ref], sla_seconds=60
    )
    assert review.get_case(_ACME, opened.case_id) == opened
    assert list(db.docs) == [f"tenants/acme/reviews/{opened.case_id}"]
    assert set(db.docs[f"tenants/acme/reviews/{opened.case_id}"]) == {
        "tenant_id",
        "session_id",
        "state",
        "priority",
        "created_at",
        "case",
    }


def test_the_queue_goes_by_priority_then_age(
    review: gcp_review.FirestoreHumanReview, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    opened = {}
    for name, priority, minutes in (("new", 90, 3), ("low", 10, 0), ("old", 90, 1)):
        monkeypatch.setattr(gcp_review, "utc_now", lambda m=minutes: start + timedelta(minutes=m))
        opened[name] = _open(review, priority)
    taken = [review.next_case(_ACME, "ana") for _ in range(4)]
    assert [c.case_id if c else None for c in taken] == [
        opened["old"],
        opened["new"],
        opened["low"],
        None,
    ]


def test_an_empty_queue_writes_nothing(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore
) -> None:
    assert review.next_case(_ACME, "ana") is None
    assert db.docs == {}


@pytest.mark.parametrize("cases", [1, 2], ids=["nada-mas", "el-siguiente"])
def test_two_interleaved_reviewers_never_get_the_same_case(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore, cases: int
) -> None:
    opened = [_open(review, priority=90 - i) for i in range(cases)]
    first: list[Any] = []
    db.before_commit = lambda: first.append(review.next_case(_ACME, "bea"))

    second = review.next_case(_ACME, "ana")

    assert first[0].case_id == opened[0] and first[0].assigned_to == "bea"
    assert (second.case_id if second else None) == (opened[1] if cases == 2 else None)
    kept = review.get_case(_ACME, opened[0])
    assert kept is not None and kept.assigned_to == "bea"


def test_an_aborted_transaction_is_retried(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore
) -> None:
    case_id = _open(review)
    db.abort_times = 1
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.case_id == case_id and db.runs == 2


@pytest.mark.parametrize("action", ["next", "release", "resolve"])
def test_persistent_contention_is_a_concurrency_error_and_writes_nothing(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore, action: str
) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    _open(review)
    before = dict(db.docs)
    db.always_abort = True
    actions: dict[str, Callable[[], Any]] = {
        "next": lambda: review.next_case(_ACME, "bea"),
        "release": lambda: review.release_case(_ACME, case_id),
        "resolve": lambda: _resolve(review, case_id, "ana"),
    }
    with pytest.raises(ConcurrencyError):
        actions[action]()
    assert db.docs == before


def test_a_reassignment_during_the_resolution_wins(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore
) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")

    def reassign() -> None:
        review.release_case(_ACME, case_id)
        review.next_case(_ACME, "bea")

    db.before_commit = reassign
    with pytest.raises(DomainError):
        _resolve(review, case_id, "ana")
    case = review.get_case(_ACME, case_id)
    assert case is not None and (case.state, case.assigned_to) == ("IN_REVIEW", "bea")


@pytest.mark.parametrize("action", ["release", "resolve"])
def test_a_case_discarded_during_a_write_does_not_come_back(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore, action: str
) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    db.before_commit = lambda: review.discard_session_cases(_ACME, _SESSION)
    with pytest.raises(DomainError):
        if action == "release":
            review.release_case(_ACME, case_id)
        else:
            _resolve(review, case_id, "ana")
    assert db.docs == {}


def test_discarding_an_assigned_case_ends_it(review: gcp_review.FirestoreHumanReview) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    review.discard_case(_ACME, case_id)
    with pytest.raises(DomainError):
        _resolve(review, case_id, "ana")
    assert review.get_case(_ACME, case_id) is None
    assert dict(review.pending_count(_ACME)) == {}


@pytest.mark.parametrize("case_id", ["", ".", "..", "__x__", "a/b", "rev/../../otro"])
def test_an_identifier_that_is_not_a_document_is_an_unknown_case(
    review: gcp_review.FirestoreHumanReview, case_id: str
) -> None:
    assert review.get_case(_ACME, case_id) is None
    review.discard_case(_ACME, case_id)
    with pytest.raises(DomainError):
        review.release_case(_ACME, case_id)
    with pytest.raises(DomainError):
        _resolve(review, case_id, "ana")


def test_a_document_of_another_tenant_is_never_read(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore
) -> None:
    case_id = _open(review)
    db.docs[f"tenants/otro/reviews/{case_id}"] = db.docs[f"tenants/acme/reviews/{case_id}"]
    with pytest.raises(TenantIsolationError):
        review.get_case(_OTHER, case_id)
    with pytest.raises(TenantIsolationError):
        review.next_case(_OTHER, "ana")


def test_purging_a_session_removes_its_assigned_case(
    db: ReviewFirestore,
    review: gcp_review.FirestoreHumanReview,
    container: Container,
    tenant: TenantId,
    flow_spec_document: dict[str, Any],
) -> None:
    object.__setattr__(container, "human_review", review)
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    client = _Client(container, tenant)
    client.document("DOC_FRONT")
    session = client.session()
    container.sessions.save(
        session.transition_to(SessionState.EXPIRED), expected_version=session.version
    )
    session_id = SessionId(client.session_id)
    case_id = review.open_case(tenant, session_id, reasons=["R1"]).case_id
    review.next_case(tenant, "ana")

    PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=PRINCIPAL, session_id=client.session_id)
    )

    assert client.session().state is SessionState.PURGED
    assert review.get_case(tenant, case_id) is None
    assert review.next_case(tenant, "bea") is None
    with pytest.raises(DomainError):
        review.resolve(tenant, case_id, outcome=DecisionOutcome.APPROVED, reviewer="ana")


@pytest.mark.parametrize("body_state", ["RESOLVED", "IN_REVIEW"])
def test_a_case_whose_body_disagrees_with_the_root_is_never_reopened(
    review: gcp_review.FirestoreHumanReview, db: ReviewFirestore, body_state: str
) -> None:
    stale = _open(review, priority=90)
    good = _open(review, priority=10)
    stored = db.docs[f"tenants/acme/reviews/{stale}"]
    stored["case"] = stored["case"].replace("PENDING_REVIEW", body_state)
    before = dict(stored)
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.case_id == good
    with pytest.raises(DomainError):
        review.release_case(_ACME, stale)
    with pytest.raises(DomainError):
        _resolve(review, stale, "ana")
    assert db.docs[f"tenants/acme/reviews/{stale}"] == before
