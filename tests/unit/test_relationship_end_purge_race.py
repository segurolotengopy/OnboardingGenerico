"""El aviso de fin de relación intercalado con la purga en cada uno de sus puntos.

Invariante: ningún expediente `DECIDED`, `RETAINED` o `BLOCKED` con el plazo vigente queda sin
sus documentos. La biometría borrada dentro del plazo sí es el comportamiento decidido.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from test_erasure import _age, _approved, _purge, _set_attributes
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.application.record_relationship_end import (
    RecordRelationshipEnd,
    RecordRelationshipEndCommand,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import ArtifactSlot, SessionState
from onboarding_generico.domain.events import verify_chain
from onboarding_generico.domain.retention import RetentionPolicy
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConcurrencyError, OnboardingError

_DECIDED = {SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED}


@pytest.fixture
def approved(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    client = _Client(container, tenant)
    client.document("DOC_FRONT")
    return _approved(client)


@pytest.fixture
def expired(approved: _Client) -> _Client:
    """Expediente con el plazo vencido: el barrido lo purga entero."""
    _age(approved, years=11)
    _set_attributes(approved, relationship_ended_at=approved.session().created_at.isoformat())
    return approved


def _notice(client: _Client, outcome: list[Any]) -> None:
    """Avisa un fin de relación de hoy, que vuelve a dejar el plazo vigente."""
    try:
        outcome.append(
            RecordRelationshipEnd(client.c).execute(
                RecordRelationshipEndCommand(
                    tenant_id=client.tenant.value,
                    subject_ref="subj-1",
                    ended_at=datetime.now(UTC).isoformat(),
                    principal=PRINCIPAL,
                )
            )
        )
    except OnboardingError as exc:
        outcome.append(exc)


def _interleave(
    patch: pytest.MonkeyPatch,
    target: Any,
    method: str,
    action: Callable[[], None],
    *,
    after: bool = False,
    nth: int = 1,
) -> None:
    """Ejecuta `action` una sola vez, antes o después de la llamada `nth` a `method`."""
    real = getattr(type(target), method)
    calls = 0

    def _wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        fire = calls == nth
        if fire and not after:
            action()
        result = real(self, *args, **kwargs)
        if fire and after:
            action()
        return result

    patch.setattr(type(target), method, _wrapped)


def _assert_invariant(client: _Client, document: Any) -> None:
    session = client.session()
    verify_chain(client.c.sessions.audit_trail(client.tenant, SessionId(client.session_id)))
    if session.state not in _DECIDED:
        return
    policy = RetentionPolicy.from_config(client.c.config.get_tenant_config(client.tenant))
    deadline = policy.purgeable_from(session.created_at, session.relationship_ended_at)
    if deadline is None or deadline > datetime.now(UTC):
        assert client.c.storage.exists(client.tenant, document), "plazo vigente y sin documento"


@pytest.mark.parametrize(
    ("port", "method", "after", "updates"),
    [
        ("sessions", "save_with_audit", False, True),
        ("storage", "delete_prefix", False, False),
        ("storage", "delete_prefix", True, False),
    ],
    ids=["antes-del-reclamo", "entre-reclamo-y-borrado", "entre-borrado-y-marca"],
)
def test_a_notice_during_a_full_purge(
    expired: _Client,
    monkeypatch: pytest.MonkeyPatch,
    port: str,
    method: str,
    after: bool,
    updates: bool,
) -> None:
    document = expired.session().document_image
    assert document is not None
    outcome: list[Any] = []
    with monkeypatch.context() as patch:
        _interleave(
            patch,
            getattr(expired.c, port),
            method,
            lambda: _notice(expired, outcome),
            after=after,
        )
        result = _purge(expired, sweep=True)

    _assert_invariant(expired, document)
    (notice,) = outcome
    if updates:
        # El aviso ganó: la purga pierde el reclamo y no borra nada.
        assert notice.updated == (expired.session_id,)
        assert result.failed == (expired.session_id,)
        assert result.objects_deleted == 0
        assert expired.c.storage.exists(expired.tenant, document)
    else:
        assert (notice.updated, notice.unchanged) == ((), (expired.session_id,))
        assert result.sessions_purged == (expired.session_id,)
        assert expired.session().state is SessionState.PURGED


def test_a_purge_that_claims_after_the_notice_read_makes_the_notice_conflict(
    expired: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = expired.session().document_image
    assert document is not None
    outcome: list[Any] = []
    purged: list[Any] = []
    with monkeypatch.context() as patch:
        _interleave(
            patch,
            expired.c.sessions,
            "list_by_subject",
            lambda: purged.append(_purge(expired, sweep=True)),
            after=True,
        )
        _notice(expired, outcome)

    _assert_invariant(expired, document)
    assert isinstance(outcome[0], ConcurrencyError)
    assert purged[0].sessions_purged == (expired.session_id,)


def test_a_claimed_file_left_by_a_failed_purge_is_not_touched_and_can_be_finished(
    expired: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _down() -> None:
        raise OnboardingError("caído")

    with monkeypatch.context() as patch:
        _interleave(patch, expired.c.storage, "delete_prefix", _down, after=True)
        with pytest.raises(OnboardingError):
            _purge(expired, sweep=True)
    before = expired.session()
    assert before.state is SessionState.RETAINED

    outcome: list[Any] = []
    _notice(expired, outcome)

    assert (outcome[0].updated, outcome[0].unchanged) == ((), (expired.session_id,))
    assert expired.session() == before
    assert _purge(expired, sweep=True).sessions_purged == (expired.session_id,)


@pytest.mark.parametrize(
    ("port", "method", "after", "nth"),
    [
        ("sessions", "save_with_audit", False, 1),
        ("storage", "delete_session_slot", False, 1),
        ("storage", "delete_session_slot", True, 3),
    ],
    ids=["antes-de-bloquear", "entre-bloqueo-y-borrado", "entre-borrado-y-guardado"],
)
def test_a_notice_during_the_biometric_erasure(
    approved: _Client,
    monkeypatch: pytest.MonkeyPatch,
    port: str,
    method: str,
    after: bool,
    nth: int,
) -> None:
    document = approved.session().document_image
    assert document is not None
    outcome: list[Any] = []
    with monkeypatch.context() as patch:
        _interleave(
            patch,
            getattr(approved.c, port),
            method,
            lambda: _notice(approved, outcome),
            after=after,
            nth=nth,
        )
        result = _purge(approved)

    _assert_invariant(approved, document)
    assert approved.c.storage.exists(approved.tenant, document)
    assert outcome[0].updated == (approved.session_id,)
    assert result.failed == (approved.session_id,)
    # Repetir el pedido completa el borrado de la biometría y conserva la fecha avisada.
    assert _purge(approved).failed == ()
    session = approved.session()
    assert session.relationship_ended_at is not None
    assert session.artifact(ArtifactSlot.SELFIE) is None
    _assert_invariant(approved, document)
