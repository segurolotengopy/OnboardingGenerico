"""Supresión de un alta sin decisión: se cancela y se purga en el mismo acto."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.application import (
    AssignCaseCommand,
    HandleManualReview,
    PurgeCommand,
    PurgeTenantData,
    ResolveCaseCommand,
    StartLiveness,
    StartLivenessCommand,
    SubmitSelfie,
    SubmitSelfieCommand,
    purge_tenant_data,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import ArtifactSlot, EventType, SessionState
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


# -- Retención legal (los plazos son configuración sin verificar con asesoría legal) --------


def _selfie(client: _Client) -> None:
    """Como `_Client.selfie`, con la clave que usa el adaptador real para la foto de referencia."""
    started = StartLiveness(client.c).execute(
        StartLivenessCommand(
            tenant_id=client.tenant.value, session_id=client.session_id, principal=PRINCIPAL
        )
    )
    photo = client.c.storage.put(
        client.tenant,
        f"sessions/{client.session_id}/{ArtifactSlot.LIVENESS_REFERENCE}-1",
        b"vivo",
        content_type="image/jpeg",
    )
    ref, key = client._upload("SELFIE", b"selfie")
    client.c.liveness.script(  # type: ignore[attr-defined]
        started.provider_session_id, score=0.97, audited_image=photo
    )
    SubmitSelfie(client.c).execute(
        SubmitSelfieCommand(
            tenant_id=client.tenant.value,
            session_id=client.session_id,
            object_key=key,
            sha256=ref.sha256,
            liveness_session_id=started.provider_session_id,
            principal=PRINCIPAL,
        )
    )


def _approved(client: _Client) -> _Client:
    """Alta con documento, selfie y foto de referencia, aprobada por una persona y sellada."""
    client.document("DOC_BACK")
    _selfie(client)
    case_id = client.decide().review_case_id
    review = HandleManualReview(client.c)
    review.assign_next(
        AssignCaseCommand(tenant_id=client.tenant.value, reviewer="ana", principal=PRINCIPAL)
    )
    review.resolve(
        ResolveCaseCommand(
            tenant_id=client.tenant.value,
            case_id=case_id,
            reviewer="ana",
            outcome="APPROVED",
            principal=PRINCIPAL,
        )
    )
    assert client.session().state is SessionState.RETAINED
    return client


@pytest.fixture
def approved(client: _Client) -> _Client:
    return _approved(client)


def _set_attributes(client: _Client, **attributes: Any) -> None:
    session = client.session()
    client.c.sessions.save(
        replace(
            session,
            attributes={**session.attributes, **attributes},
            version=session.version + 1,
        ),
        expected_version=session.version,
    )


def _configure(client: _Client, **config: Any) -> None:
    client.c.config.register_tenant(client.tenant, config)  # type: ignore[attr-defined]


def _purge(client: _Client, *, sweep: bool = False, **options: Any) -> Any:
    return PurgeTenantData(client.c).execute(
        PurgeCommand(
            tenant_id=client.tenant.value,
            principal=PRINCIPAL,
            session_id=None if sweep else client.session_id,
            **options,
        )
    )


def _clock(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: moment)


@pytest.mark.parametrize(("jurisdiction", "years"), [("BO", 10), ("MX", 10), ("PY", 5), ("EU", 5)])
def test_each_jurisdiction_keeps_the_file_until_its_exact_limit(
    approved: _Client, monkeypatch: pytest.MonkeyPatch, jurisdiction: str, years: int
) -> None:
    _configure(approved, jurisdiction=jurisdiction)
    ended = approved.session().created_at + timedelta(days=30)
    _set_attributes(approved, relationship_ended_at=ended.isoformat())
    limit = ended.replace(year=ended.year + years)

    _clock(monkeypatch, limit - timedelta(microseconds=1))
    early = _purge(approved)
    assert early.sessions_purged == () and early.failed == ()
    assert early.retained == (
        {
            "session_id": approved.session_id,
            "code": "OG_RETENTION_ACTIVE",
            "purgeable_from": limit.isoformat(),
        },
    )

    _clock(monkeypatch, limit)
    late = _purge(approved)
    assert late.sessions_purged == (approved.session_id,) and late.retained == ()
    assert approved.session().state is SessionState.PURGED
    assert approved.c.storage.object_count(approved.tenant) == 0


@pytest.mark.parametrize(
    "config",
    [
        {"jurisdiction": "AR"},
        {"jurisdiction": "MX", "retention": {"kyc_file_years": 1}},
    ],
)
@pytest.mark.parametrize("sweep", [False, True])
def test_an_unusable_configuration_never_deletes_a_file(
    approved: _Client, config: dict[str, Any], sweep: bool
) -> None:
    _set_attributes(approved, relationship_ended_at=datetime(2000, 1, 1, tzinfo=UTC).isoformat())
    before = approved.session()
    objects = approved.c.storage.object_count(approved.tenant)
    _configure(approved, **config)

    result = _purge(approved, sweep=sweep)

    assert result.failed == (approved.session_id,)
    assert result.sessions_purged == () and result.retained == ()
    assert approved.session() == before
    assert approved.c.storage.object_count(approved.tenant) == objects


def test_an_invalid_end_date_never_deletes_a_file(approved: _Client) -> None:
    _set_attributes(approved, relationship_ended_at="2000-01-01T00:00:00")
    before = approved.session()

    assert _purge(approved).failed == (approved.session_id,)
    assert approved.session() == before


def test_a_merchant_that_is_not_obliged_purges_everything_on_request(approved: _Client) -> None:
    _configure(approved, jurisdiction="MX", retention={"regulated_entity": False})

    swept = _purge(approved, sweep=True)
    assert swept.sessions_purged == ()
    assert approved.session().state is SessionState.RETAINED

    assert _purge(approved).sessions_purged == (approved.session_id,)
    assert approved.c.storage.object_count(approved.tenant) == 0


def test_an_undecided_session_is_purged_whatever_the_retention(client: _Client) -> None:
    _configure(client, jurisdiction="AR")

    result = _purge(client)

    assert result.sessions_purged == (client.session_id,) and result.retained == ()
