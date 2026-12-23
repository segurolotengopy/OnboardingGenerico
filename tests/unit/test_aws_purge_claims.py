"""Purga: atributos de idempotencia, conflicto de auditoría y sesiones todavía activas."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import DynamoDbIdempotencyStore
from onboarding_generico.adapters.gcp import persistence as gcp_persistence
from onboarding_generico.adapters.gcp.persistence import FirestoreIdempotencyStore
from onboarding_generico.adapters.inmemory import InMemoryIdempotencyStore
from onboarding_generico.application.purge_tenant_data import PurgeCommand, PurgeTenantData
from onboarding_generico.config import Settings
from onboarding_generico.container import (
    Container,
    build_inmemory_container,
    provision_demo_tenant,
)
from onboarding_generico.domain.enums import (
    Capability,
    DocumentType,
    SessionState,
)
from onboarding_generico.domain.session import OnboardingSession, Step
from onboarding_generico.domain.value_objects import (
    FlowSpecRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from onboarding_generico.errors import AuditSequenceConflictError

TENANT = TenantId("acme")
PRINCIPAL = "svc-gdpr"


@pytest.fixture()
def container() -> Container:
    built = build_inmemory_container(Settings())
    provision_demo_tenant(built, TENANT, principal=PRINCIPAL)
    return built


def _session(container: Container, *, expired: bool = True) -> str:
    session = OnboardingSession.start(
        tenant_id=TENANT,
        subject=SubjectRef("sujeto-1"),
        country="BO",
        document_type=next(iter(DocumentType)),
        tier="IAL2",
        spec_ref=FlowSpecRef(key="k", version="3", content_hash="sha256:" + "a" * 64),
        steps=(Step(step_id="ocr", capability=Capability.OCR_DOCUMENT),),
        ttl_seconds=3600,
    )
    if expired:
        session = session.transition_to(SessionState.EXPIRED)
    container.sessions.save(session)
    sid = session.session_id.value
    container.idempotency.record_result(TENANT, "claims", sid, {"encrypted": {"c": "secreto"}})
    return sid


def _purge(container: Container, session_id: str | None = None, **kw: Any) -> Any:
    command = PurgeCommand(
        tenant_id=TENANT.value,
        principal=PRINCIPAL,
        session_id=session_id,
        incomplete_older_than_seconds=-60,
        **kw,
    )
    return PurgeTenantData(container).execute(command)


class _Table:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def update_item(self, **kw: Any) -> None:
        item = self.items.setdefault(kw["Key"]["SK"], {})
        item[kw["ExpressionAttributeNames"]["#r"]] = kw["ExpressionAttributeValues"][":r"]

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get(kw["Key"]["SK"])
        return {"Item": item} if item else {}

    def Table(self, name: str) -> _Table:  # noqa: N802 - hace también de recurso
        return self


class _Firestore:
    """Un solo documento; `set(merge=True)` fusiona los mapas no vacíos, como Firestore."""

    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None

    def collection(self, name: str) -> _Firestore:
        return self

    def document(self, name: str) -> _Firestore:
        return self

    def set(self, data: dict[str, Any], *, merge: bool) -> None:
        assert merge
        self.data = self.data or {}
        self.data["result"] = {**self.data.get("result", {}), **data["result"]}

    def get(self) -> Any:
        data = self.data

        class _Snapshot:
            exists = data is not None

            def to_dict(self) -> dict[str, Any] | None:
                return data

        return _Snapshot()


@pytest.mark.parametrize("store", ["memoria", "dynamodb", "firestore"])
def test_purge_erases_the_encrypted_claims(
    container: Container, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    table = _Table()
    monkeypatch.setattr(persistence, "resource", lambda service, region: table)
    firestore = _Firestore()
    monkeypatch.setattr(gcp_persistence, "firestore_client", lambda project: firestore)
    idempotency = {
        "memoria": InMemoryIdempotencyStore,
        "dynamodb": lambda: DynamoDbIdempotencyStore(Settings()),
        "firestore": lambda: FirestoreIdempotencyStore(Settings()),
    }[store]()
    container = dataclasses.replace(container, idempotency=idempotency)
    sid = _session(container)
    _purge(container, sid, dry_run=True)
    assert "secreto" in str(idempotency.result_for(TENANT, "claims", sid))
    _purge(container, sid)
    assert idempotency.result_for(TENANT, "claims", sid) == {"encrypted": None}


def test_a_failure_erasing_the_claims_leaves_the_session_unmarked_and_retryable(
    container: Container,
) -> None:
    sid = _session(container)
    real = container.idempotency

    class _Broken:
        def record_result(self, *args: Any) -> None:
            raise RuntimeError("caído")

    with pytest.raises(RuntimeError):
        _purge(dataclasses.replace(container, idempotency=_Broken()), sid)  # type: ignore[arg-type]
    assert "secreto" in str(real.result_for(TENANT, "claims", sid))
    assert _purge(container, sid).sessions_purged == (sid,)
    assert real.result_for(TENANT, "claims", sid) == {"encrypted": None}


def test_an_exhausted_audit_conflict_is_reported_and_the_sweep_continues(
    container: Container,
) -> None:
    first, second = _session(container), _session(container)
    real = container.sessions

    class _Conflicting:
        def append_audit_event(self, event: Any) -> Any:
            if event.session_id == first:
                raise AuditSequenceConflictError("ocupada", sequence=event.sequence)
            return real.append_audit_event(event)

        def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
            if session.session_id.value == first:
                raise AuditSequenceConflictError("ocupada", sequence=events[0].sequence)
            return real.save_with_audit(session, events, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    broken = dataclasses.replace(container, sessions=_Conflicting())  # type: ignore[arg-type]
    result = _purge(broken)
    assert result.failed == (first,) and result.sessions_purged == (second,)


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_decided_unsealed_session_keeps_its_document_and_claims(
    container: Container, dry_run: bool
) -> None:
    """Bajo retención: se sella y pierde solo la biometría."""
    sid = _session(container, expired=False)
    ref = container.storage.put(TENANT, f"sessions/{sid}/DOC_FRONT", b"imagen")
    session = container.sessions.get(TENANT, SessionId(sid))
    container.sessions.save(dataclasses.replace(session, state=SessionState.DECIDED))
    result = _purge(container, sid, dry_run=dry_run)
    assert result.sessions_purged == () and result.failed == ()
    assert [entry["session_id"] for entry in result.retained] == [sid]
    assert container.storage.exists(TENANT, ref)
    assert "secreto" in str(container.idempotency.result_for(TENANT, "claims", sid))


def test_purge_deletes_the_review_cases_of_the_session(container: Container) -> None:
    sid, other = _session(container), _session(container)
    review = container.human_review
    mine = review.open_case(TENANT, SessionId(sid), reasons=["R1"])
    kept = review.open_case(TENANT, SessionId(other), reasons=["R1"])
    _purge(container, sid)
    assert review.get_case(TENANT, mine.case_id) is None
    assert review.get_case(TENANT, kept.case_id) is not None
