"""Guardado atómico de sesión y auditoría: repositorio en memoria y `PendingAudit`."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from onboarding_generico.adapters.inmemory.repositories import InMemorySessionRepository
from onboarding_generico.application.pending_audit import MAX_SEQUENCE_ATTEMPTS, PendingAudit
from onboarding_generico.domain.enums import Capability, DocumentType, EventType
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import OnboardingSession, Step
from onboarding_generico.domain.value_objects import FlowSpecRef, ProviderRef, SubjectRef, TenantId
from onboarding_generico.errors import AuditSequenceConflictError, ConcurrencyError

TENANT = TenantId("acme")


def _session() -> OnboardingSession:
    return OnboardingSession.start(
        tenant_id=TENANT,
        subject=SubjectRef("sujeto-1"),
        country="BO",
        document_type=next(iter(DocumentType)),
        tier="IAL2",
        spec_ref=FlowSpecRef(key="k", version="3", content_hash="sha256:" + "a" * 64),
        steps=(Step(step_id="liveness", capability=Capability.BIOMETRICS_LIVENESS),),
        ttl_seconds=3600,
    )


def _events(session: OnboardingSession, n: int) -> list[Any]:
    chain = AuditChain(TENANT.value, session.session_id.value)
    for i in range(n):
        chain.append(EventType.SESSION_CREATED, actor="a", attributes={"n": i})
    return list(chain.events)


def test_save_with_audit_stores_session_and_events() -> None:
    repo = InMemorySessionRepository()
    session = _session()
    events = _events(session, 2)
    repo.save_with_audit(session, events, expected_version=0)
    assert repo.get(TENANT, session.session_id) == session
    assert repo.audit_trail(TENANT, session.session_id) == tuple(events)


def test_a_taken_sequence_leaves_the_session_unchanged() -> None:
    repo = InMemorySessionRepository()
    session = _session()
    repo.save(session, expected_version=0)
    events = _events(session, 2)
    repo.append_audit_event(events[1])
    advanced = session.start_step("liveness", ProviderRef("p", "1"))
    with pytest.raises(AuditSequenceConflictError):
        repo.save_with_audit(advanced, events, expected_version=session.version)
    assert repo.get(TENANT, session.session_id) == session
    assert repo.audit_trail(TENANT, session.session_id) == (events[1],)


def test_a_version_mismatch_writes_no_events() -> None:
    repo = InMemorySessionRepository()
    session = _session()
    repo.save(session, expected_version=0)
    with pytest.raises(ConcurrencyError) as caught:
        repo.save_with_audit(session, _events(session, 1), expected_version=7)
    assert not isinstance(caught.value, AuditSequenceConflictError)
    assert repo.audit_trail(TENANT, session.session_id) == ()


def test_commit_chains_after_the_stored_trail_and_returns_the_chain() -> None:
    repo = InMemorySessionRepository()
    session = _session()
    repo.save_with_audit(session, _events(session, 1), expected_version=0)
    audit = PendingAudit(repo, TENANT, session.session_id)
    audit.append(EventType.STEP_COMPLETED, actor="x", attributes={})
    chain = audit.commit(
        replace(session, version=session.version), expected_version=session.version
    )
    assert len(chain) == 2
    verify_chain(repo.audit_trail(TENANT, session.session_id))


class _TakesSequenceOnce:
    """Antes del primer guardado, otro escritor añade un evento a la cadena."""

    def __init__(self, real: InMemorySessionRepository, session: OnboardingSession, times: int):
        self._real = real
        self._session = session
        self.times = times
        self.attempts = 0

    def save_with_audit(self, session: Any, events: Any, **kwargs: Any) -> Any:
        self.attempts += 1
        if self.times > 0:
            self.times -= 1
            trail = self._real.audit_trail(TENANT, self._session.session_id)
            chain = AuditChain(TENANT.value, self._session.session_id.value, trail)
            self._real.append_audit_event(
                chain.append(EventType.REVIEW_OPENED, actor="otro", attributes={})
            )
        return self._real.save_with_audit(session, events, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_commit_retries_when_another_writer_took_the_sequence() -> None:
    real = InMemorySessionRepository()
    session = _session()
    real.save(session, expected_version=0)
    double = _TakesSequenceOnce(real, session, times=1)
    audit = PendingAudit(double, TENANT, session.session_id)  # type: ignore[arg-type]
    audit.append(EventType.STEP_COMPLETED, actor="x", attributes={})
    chain = audit.commit(session, expected_version=session.version)
    assert double.attempts == 2
    assert len(chain) == 2
    trail = real.audit_trail(TENANT, session.session_id)
    assert [str(e.event_type) for e in trail] == ["REVIEW_OPENED", "STEP_COMPLETED"]
    verify_chain(trail)


def test_commit_gives_up_after_the_attempt_limit_and_saves_nothing() -> None:
    real = InMemorySessionRepository()
    session = _session()
    real.save(session, expected_version=0)
    advanced = replace(session, version=session.version + 1)
    double = _TakesSequenceOnce(real, session, times=99)
    audit = PendingAudit(double, TENANT, session.session_id)  # type: ignore[arg-type]
    audit.append(EventType.STEP_COMPLETED, actor="x", attributes={})
    with pytest.raises(AuditSequenceConflictError):
        audit.commit(advanced, expected_version=session.version)
    assert double.attempts == MAX_SEQUENCE_ATTEMPTS
    assert real.get(TENANT, session.session_id) == session


def test_flush_rechains_and_retries_on_a_taken_sequence() -> None:
    real = InMemorySessionRepository()
    session = _session()
    audit = PendingAudit(real, TENANT, session.session_id)
    audit.append(EventType.SESSION_CREATED, actor="x", attributes={})
    audit.append(EventType.STEP_COMPLETED, actor="x", attributes={})
    original = real.append_audit_event
    state = {"fired": False}

    def racing(event: Any) -> Any:
        if not state["fired"]:
            state["fired"] = True
            chain = AuditChain(TENANT.value, session.session_id.value)
            original(chain.append(EventType.REVIEW_OPENED, actor="otro", attributes={}))
        return original(event)

    real.append_audit_event = racing  # type: ignore[method-assign]
    audit.flush()
    trail = real.audit_trail(TENANT, session.session_id)
    assert [str(e.event_type) for e in trail] == [
        "REVIEW_OPENED",
        "SESSION_CREATED",
        "STEP_COMPLETED",
    ]
    verify_chain(trail)
