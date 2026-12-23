"""Una decisión intercalada en cualquier punto de la purga no deja datos a medias."""

from __future__ import annotations

import contextlib
import dataclasses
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
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import OnboardingError

#: Puntos de la purga: (puerto, operación, número de llamada). La primera es la reserva.
POINTS = (
    ("sessions", "save_with_audit", 1),
    ("storage", "delete_prefix", 1),
    ("storage", "seal_upload", 1),
    ("idempotency", "record_result", 1),
    ("human_review", "discard_session_cases", 1),
    ("sessions", "save_with_audit", 2),
)


@pytest.fixture()
def settings(settings: Settings) -> Settings:
    """Con la aprobación automática encendida: se esperan cotejos que aprueban."""
    return dataclasses.replace(settings, document_face_auto_match=True)


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    made = _Client(container, tenant)
    made.document("DOC_FRONT")
    made.selfie()
    return made


class _Hooked:
    def __init__(self, real: Any, method: str, nth: int, hook: Callable[[], None]) -> None:
        self.real, self.method, self.nth, self.hook = real, method, nth, hook
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        original = getattr(self.real, name)
        if name != self.method:
            return original

        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            if self.calls == self.nth:
                self.hook()
            return original(*args, **kwargs)

        return call


def _purge(client: _Client) -> Any:
    return PurgeTenantData(client.c).execute(
        PurgeCommand(
            tenant_id=client.tenant.value, principal=PRINCIPAL, session_id=client.session_id
        )
    )


def _prepare(client: _Client, action: str) -> Callable[[], None]:
    if action == "decide":
        return client.decide
    session = client.session()
    if session.state is not SessionState.PROCESSING:
        session = session.transition_to(SessionState.PROCESSING)
    client.c.sessions.save(
        session.transition_to(SessionState.PENDING_REVIEW),
        expected_version=client.session().version,
    )
    case = client.c.human_review.open_case(
        client.tenant, SessionId(client.session_id), reasons=["R1"]
    )

    HandleManualReview(client.c).assign_next(
        AssignCaseCommand(tenant_id=client.tenant.value, reviewer="ana", principal=PRINCIPAL)
    )

    def resolve() -> None:
        HandleManualReview(client.c).resolve(
            ResolveCaseCommand(
                tenant_id=client.tenant.value,
                case_id=case.case_id,
                reviewer="ana",
                outcome="APPROVED",
                principal=PRINCIPAL,
            )
        )

    return resolve


@pytest.mark.parametrize("action", ["decide", "resolve"])
@pytest.mark.parametrize(("port", "method", "nth"), POINTS)
def test_a_decision_during_the_purge_never_leaves_half_a_record(
    client: _Client, action: str, port: str, method: str, nth: int
) -> None:
    act = _prepare(client, action)
    photo = client.session().document_image
    assert photo is not None
    real = getattr(client.c, port)
    fired: list[bool] = []

    def hook() -> None:
        fired.append(True)
        object.__setattr__(client.c, port, real)
        with contextlib.suppress(OnboardingError):
            act()
        object.__setattr__(client.c, port, wrapper)

    wrapper = _Hooked(real, method, nth, hook)
    object.__setattr__(client.c, port, wrapper)
    try:
        result = _purge(client)
    finally:
        object.__setattr__(client.c, port, real)

    assert fired
    session = client.session()
    if (port, method, nth) == POINTS[0]:
        # La decisión llegó antes de la reserva: gana y no se borra nada.
        assert result.failed == (client.session_id,) and result.objects_deleted == 0
        assert session.state is SessionState.RETAINED
        assert client.c.storage.exists(client.tenant, photo)
    else:
        assert result.failed == () and session.state is SessionState.PURGED
        assert session.artifacts == () and session.evidences == ()
        assert client.c.storage.object_count(client.tenant) == 0


def test_an_interrupted_purge_leaves_a_cancelled_session_that_a_retry_finishes(
    client: _Client,
) -> None:
    real = client.c.storage

    def boom() -> None:
        raise OnboardingError("almacén caído")

    object.__setattr__(client.c, "storage", _Hooked(real, "delete_prefix", 1, boom))
    try:
        with pytest.raises(OnboardingError):
            _purge(client)
    finally:
        object.__setattr__(client.c, "storage", real)

    assert client.session().state is SessionState.CANCELLED
    with pytest.raises(OnboardingError):
        client.decide()
    assert _purge(client).sessions_purged == (client.session_id,)


@pytest.mark.parametrize("state", [SessionState.EXPIRED, SessionState.CANCELLED])
def test_a_closed_session_that_changed_is_not_deleted(client: _Client, state: SessionState) -> None:
    session = client.session()
    closed = session.transition_to(state)
    client.c.sessions.save(closed, expected_version=session.version)
    photo = closed.document_image
    real = client.c.sessions

    def other_writer() -> None:
        real.save(closed.claim_for_purge(), expected_version=closed.version)

    object.__setattr__(client.c, "sessions", _Hooked(real, "save_with_audit", 1, other_writer))
    try:
        result = _purge(client)
    finally:
        object.__setattr__(client.c, "sessions", real)

    assert result.failed == (client.session_id,)
    assert photo is not None and client.c.storage.exists(client.tenant, photo)
