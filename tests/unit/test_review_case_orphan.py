"""El caso de revisión no sobrevive a una decisión que no se guardó."""

from __future__ import annotations

from typing import Any

import pytest
from test_flow_variants import _Client

from onboarding_generico.application import PurgeCommand, PurgeTenantData
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import ConcurrencyError


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    """Sesión lista para decidir que va a revisión: nunca se envió la selfie."""
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    made = _Client(container, tenant)
    made.document("DOC_FRONT")
    made.act("exhaust_selfie")
    return made


def _open_cases(client: _Client) -> int:
    return sum(client.c.human_review.pending_count(client.tenant).values())


def _fail_the_save(client: _Client, before: Any) -> None:
    real = client.c.sessions

    class _Fails:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def save_with_audit(self, session: Any, *args: Any, **kwargs: Any) -> Any:
            before(real, session, args, kwargs)
            raise ConcurrencyError("otro escritor avanzó la versión")

    object.__setattr__(client.c, "sessions", _Fails())
    try:
        with pytest.raises(ConcurrencyError):
            client.decide()
    finally:
        object.__setattr__(client.c, "sessions", real)


def test_a_purge_during_the_decision_leaves_no_case(client: _Client) -> None:
    """La purga termina, con su descarte de casos, justo antes de que se abra el caso."""
    reviews = client.c.human_review

    class _PurgedFirst:
        def __getattr__(self, name: str) -> Any:
            return getattr(reviews, name)

        def open_case(self, *args: Any, **kwargs: Any) -> Any:
            sessions = client.c.sessions
            current = client.session()
            # La purga solo admite sesiones cerradas: primero vence.
            expired = current.transition_to(SessionState.EXPIRED)
            sessions.save(expired, expected_version=current.version)
            client.c.authorization.grant("svc-gdpr", client.tenant, "*")  # type: ignore[attr-defined]
            PurgeTenantData(client.c).execute(
                PurgeCommand(tenant_id=client.tenant.value, session_id=client.session_id)
            )
            assert client.session().state is SessionState.PURGED
            return reviews.open_case(*args, **kwargs)

    object.__setattr__(client.c, "human_review", _PurgedFirst())
    try:
        with pytest.raises(ConcurrencyError):
            client.decide()
    finally:
        object.__setattr__(client.c, "human_review", reviews)

    assert _open_cases(client) == 0


def test_a_failed_save_leaves_no_case(client: _Client) -> None:
    _fail_the_save(client, lambda *_: None)

    assert _open_cases(client) == 0
    assert client.decide().review_case_id is not None
    assert _open_cases(client) == 1


def test_the_case_is_kept_when_the_decision_was_saved(client: _Client) -> None:
    def committed(real: Any, session: Any, args: Any, kwargs: Any) -> None:
        real.save_with_audit(session, *args, **kwargs)

    _fail_the_save(client, committed)

    assert client.session().state is SessionState.PENDING_REVIEW
    assert _open_cases(client) == 1


def test_only_the_case_of_the_failed_run_is_discarded(client: _Client) -> None:
    """Otro escritor abrió su caso entretanto: ese no se toca."""

    def another_writer(real: Any, session: Any, args: Any, kwargs: Any) -> None:
        client.c.human_review.open_case(client.tenant, session.session_id, reasons=("AJENO",))

    _fail_the_save(client, another_writer)

    assert _open_cases(client) == 1
