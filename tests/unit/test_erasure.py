"""Supresión de un alta sin decisión: se cancela y se purga en el mismo acto."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from offboarding_support import reactivate, requested_long_ago, suspend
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
from onboarding_generico.application.purge_tenant_data import OFFBOARDING_SCOPE
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import ArtifactSlot, EventType, SessionState
from onboarding_generico.domain.events import AuditChain
from onboarding_generico.domain.session import UNDECIDED_STATES
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import (
    ConcurrencyError,
    DomainError,
    OnboardingError,
    ValidationError,
)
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
    if by_tenant:
        suspend(client.c, client.tenant)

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


def _age(client: _Client, *, years: int) -> None:
    session = client.session()
    created = session.created_at.replace(year=session.created_at.year - years)
    client.c.sessions.save(
        replace(session, created_at=created, version=session.version + 1),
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


UNUSABLE = [
    {"jurisdiction": "AR"},
    {"jurisdiction": "MX", "retention": {"kyc_file_retention_days": "3650"}},
]


def _assert_unevaluated(client: _Client, result: Any) -> None:
    assert result.failed == (client.session_id,)
    assert result.sessions_purged == () and result.retained == ()
    assert result.as_dict()["failure_reasons"] == [
        {"session_id": client.session_id, "code": "OG_RETENTION_UNEVALUATED"}
    ]


@pytest.mark.parametrize("config", UNUSABLE)
def test_an_unusable_configuration_erases_biometrics_and_keeps_the_file(
    approved: _Client, config: dict[str, Any]
) -> None:
    _configure(approved, **config)

    _assert_unevaluated(approved, _purge(approved))
    _assert_minimized(approved)
    # Repetir informa lo mismo y no cambia nada.
    after = approved.session()
    _assert_unevaluated(approved, _purge(approved))
    assert approved.session() == after


def test_an_invalid_end_date_erases_biometrics_and_keeps_the_file(approved: _Client) -> None:
    _set_attributes(approved, relationship_ended_at="2000-01-01T00:00:00")

    _assert_unevaluated(approved, _purge(approved))
    _assert_minimized(approved)


@pytest.mark.parametrize("config", UNUSABLE)
def test_the_sweep_never_touches_a_file_it_cannot_evaluate(
    approved: _Client, config: dict[str, Any]
) -> None:
    _set_attributes(approved, relationship_ended_at=datetime(2000, 1, 1, tzinfo=UTC).isoformat())
    _age(approved, years=30)
    before = approved.session()
    objects = approved.c.storage.object_count(approved.tenant)
    _configure(approved, **config)

    _assert_unevaluated(approved, _purge(approved, sweep=True))
    assert approved.session() == before
    assert approved.c.storage.object_count(approved.tenant) == objects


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


def _keys(client: _Client) -> set[str]:
    """Nombre final de las claves de la sesión que conservan contenido."""
    stored = client.c.storage._objects
    return {key.rsplit("/", 1)[1] for key, value in stored.items() if not value.sealed}


def _assert_minimized(client: _Client) -> None:
    session = client.session()
    assert session.state is SessionState.BLOCKED
    assert [a.slot for a in session.artifacts] == [ArtifactSlot.DOC_FRONT, ArtifactSlot.DOC_BACK]
    assert "liveness" not in session.attributes
    assert "biometrics_erased_at" in session.attributes
    assert _keys(client) == {"DOC_FRONT", "DOC_BACK"}


def test_a_request_within_the_period_erases_biometrics_and_keeps_the_restricted_file(
    approved: _Client,
) -> None:
    before = approved.session()
    claims = approved.c.idempotency.result_for(approved.tenant, CLAIMS_SCOPE, approved.session_id)
    assert claims is not None and claims["encrypted"] is not None

    result = _purge(approved)

    assert result.failed == () and result.sessions_purged == ()
    assert result.objects_deleted == 2
    assert [r["session_id"] for r in result.retained] == [approved.session_id]
    assert result.retained[0]["purgeable_from"] is None
    _assert_minimized(approved)
    after = approved.session()
    assert after.evidences == before.evidences
    assert after.external_ref == before.external_ref
    assert (
        approved.c.idempotency.result_for(approved.tenant, CLAIMS_SCOPE, approved.session_id)
        == claims
    )
    trail = approved.c.sessions.audit_trail(approved.tenant, SessionId(approved.session_id))
    AuditChain(approved.tenant.value, approved.session_id, trail).verify()
    assert [e.event_type for e in trail[-3:]] == [
        EventType.PURGE_REQUESTED,
        EventType.RETENTION_APPLIED,
        EventType.SESSION_STATE_CHANGED,
    ]
    assert trail[-1].attributes["reason"] == "biometrics_erased"
    assert "subj-1" not in str([dict(e.attributes) for e in trail])

    # No se puede reabrir, y repetir el pedido no escribe nada más.
    with pytest.raises(DomainError):
        approved.document("DOC_FRONT")
    assert _purge(approved).failed == ()
    assert approved.session() == after
    assert approved.c.sessions.audit_trail(approved.tenant, SessionId(approved.session_id)) == trail


def test_a_dry_run_only_reports_the_retention(approved: _Client) -> None:
    before = approved.session()
    objects = approved.c.storage.object_count(approved.tenant)

    result = _purge(approved, dry_run=True)

    assert [r["session_id"] for r in result.retained] == [approved.session_id]
    assert approved.session() == before
    assert approved.c.storage.object_count(approved.tenant) == objects


def test_the_retention_sweep_does_not_touch_a_file_under_retention(approved: _Client) -> None:
    _set_attributes(approved, relationship_ended_at=datetime.now(UTC).isoformat())
    before = approved.session()
    objects = approved.c.storage.object_count(approved.tenant)

    result = _purge(approved, sweep=True)

    assert result.sessions_purged == () and result.failed == ()
    assert approved.session() == before
    assert approved.c.storage.object_count(approved.tenant) == objects


@pytest.mark.parametrize("shred", [False, True])
@pytest.mark.parametrize("session_id", ["", "   "])
def test_an_empty_session_id_is_rejected_without_touching_anything(
    approved: _Client, session_id: str, shred: bool
) -> None:
    _configure(approved, jurisdiction="MX", retention={"regulated_entity": False})
    before = approved.session()
    objects = approved.c.storage.object_count(approved.tenant)

    with pytest.raises(ValidationError):
        PurgeTenantData(approved.c).execute(
            PurgeCommand(
                tenant_id=approved.tenant.value,
                principal=PRINCIPAL,
                session_id=session_id,
                shred_tenant_key=shred,
            )
        )

    assert approved.session() == before
    assert approved.c.storage.object_count(approved.tenant) == objects


def test_an_exempt_merchant_with_its_own_period_keeps_the_file_until_then(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(
        approved,
        jurisdiction="MX",
        retention={"regulated_entity": False, "kyc_file_retention_days": 100},
    )
    created = approved.session().created_at
    _set_attributes(approved, relationship_ended_at=created.isoformat())
    limit = created + timedelta(days=100)

    _clock(monkeypatch, limit - timedelta(days=1))
    assert _purge(approved, sweep=True).sessions_purged == ()
    result = _purge(approved)

    assert result.sessions_purged == ()
    assert [r["purgeable_from"] for r in result.retained] == [limit.isoformat()]
    _assert_minimized(approved)

    _clock(monkeypatch, limit)
    assert _purge(approved, sweep=True).sessions_purged == (approved.session_id,)


def test_an_exempt_merchant_with_its_own_period_keeps_the_key_on_offboarding(
    approved: _Client,
) -> None:
    _configure(
        approved,
        jurisdiction="MX",
        retention={"regulated_entity": False, "kyc_file_retention_days": 100},
    )

    result = _offboard(approved)

    assert result.sessions_purged == ()
    assert result.key_withheld is True and result.key_shredded is False
    _assert_minimized(approved)


class _Cut:
    """Puerto que falla en la llamada `nth` de `method`, antes o después de hacerla."""

    def __init__(self, real: Any, method: str, nth: int, error: Exception, after: bool) -> None:
        self._real, self._method, self._nth = real, method, nth
        self._error, self._after, self._calls = error, after, 0

    def __getattr__(self, name: str) -> Any:
        original = getattr(self._real, name)
        if name != self._method:
            return original

        def call(*args: Any, **kwargs: Any) -> Any:
            self._calls += 1
            if self._calls != self._nth:
                return original(*args, **kwargs)
            if self._after:
                original(*args, **kwargs)
            raise self._error

        return call


def _interrupted_purge(client: _Client, port: str, cut: tuple[Any, ...], *, sweep: bool) -> None:
    real = getattr(client.c, port)
    object.__setattr__(client.c, port, _Cut(real, *cut))
    try:
        result = _purge(client, sweep=sweep)
    except OnboardingError:
        pass
    else:
        assert result.failed == (client.session_id,) and result.retained == ()
    finally:
        object.__setattr__(client.c, port, real)


@pytest.mark.parametrize("retry_by_sweep", [False, True])
@pytest.mark.parametrize(
    ("port", "method", "nth", "after"),
    [
        ("sessions", "save_with_audit", 1, True),
        ("storage", "delete_session_slot", 1, False),
        ("storage", "delete_session_slot", 3, False),
        ("storage", "seal_upload", 1, False),
        ("sessions", "save_with_audit", 2, False),
        ("sessions", "save_with_audit", 2, True),
    ],
)
def test_an_interrupted_erasure_is_finished_later(
    approved: _Client, port: str, method: str, nth: int, after: bool, retry_by_sweep: bool
) -> None:
    error = OnboardingError("caído")
    _interrupted_purge(approved, port, (method, nth, error, after), sweep=False)
    assert approved.session().state is SessionState.BLOCKED

    result = _purge(approved, sweep=retry_by_sweep)

    assert result.failed == () and result.sessions_purged == ()
    _assert_minimized(approved)
    trail = approved.c.sessions.audit_trail(approved.tenant, SessionId(approved.session_id))
    AuditChain(approved.tenant.value, approved.session_id, trail).verify()


@pytest.mark.parametrize("nth", [1, 2])
def test_a_version_conflict_during_the_erasure_is_reported_as_failed(
    approved: _Client, nth: int
) -> None:
    error = ConcurrencyError("otro escritor")
    _interrupted_purge(approved, "sessions", ("save_with_audit", nth, error, False), sweep=False)

    assert _purge(approved).failed == ()
    _assert_minimized(approved)


def test_a_limitation_without_an_erasure_request_is_left_alone(approved: _Client) -> None:
    session = approved.session()
    approved.c.sessions.save(session.block(), expected_version=session.version)
    before = approved.session()

    for sweep in (False, True):
        result = _purge(approved, sweep=sweep)
        assert result.skipped_blocked == (approved.session_id,) and result.retained == ()
    assert approved.session() == before


def test_an_audit_conflict_on_a_skipped_file_does_not_stop_the_offboarding(
    approved: _Client,
) -> None:
    session = approved.session()
    approved.c.sessions.save(session.block(), expected_version=session.version)
    other = SessionId("0" * 32)
    approved.c.sessions.save(
        replace(
            session,
            session_id=other,
            state=SessionState.CREATED,
            external_ref=None,
        )
    )
    error = ConcurrencyError("auditoría en disputa")
    object.__setattr__(
        approved.c, "sessions", _Cut(approved.c.sessions, "append_audit_event", 1, error, False)
    )

    result = _offboard(approved)

    assert result.failed == (approved.session_id,) and result.skipped_blocked == ()
    assert result.sessions_purged == (other.value,) and result.key_shredded is False


def test_an_expired_restricted_file_is_purged_by_the_sweep(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _purge(approved)
    ended = approved.session().created_at
    _set_attributes(approved, relationship_ended_at=ended.isoformat())
    _clock(monkeypatch, ended.replace(year=ended.year + 10))

    result = _purge(approved, sweep=True)

    assert result.sessions_purged == (approved.session_id,) and result.retained == ()
    assert approved.session().state is SessionState.PURGED
    assert approved.c.storage.object_count(approved.tenant) == 0


def test_the_sweep_reports_every_retained_file_with_or_without_an_end_date(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = approved.session().created_at
    later = created.replace(year=created.year + 50)

    # Sin fin de relación registrado, el plazo no vence nunca.
    _clock(monkeypatch, later)
    result = _purge(approved, sweep=True)
    assert result.sessions_purged == ()
    assert [r["purgeable_from"] for r in result.retained] == [None]

    _set_attributes(approved, relationship_ended_at=created.isoformat())
    limit = created.replace(year=created.year + 10)
    _clock(monkeypatch, created.replace(year=created.year + 9))
    assert [r["purgeable_from"] for r in _purge(approved, sweep=True).retained] == [
        limit.isoformat()
    ]

    # En el límite exacto el barrido ya lo purga.
    _clock(monkeypatch, limit)
    assert _purge(approved, sweep=True).sessions_purged == (approved.session_id,)


def test_skipped_files_never_hide_an_expired_one(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Más expedientes omitidos, y más antiguos, que el tope de 500 de los otros listados."""
    template = approved.session()
    created = template.created_at
    for index in range(501):
        approved.c.sessions.save(
            replace(
                template,
                session_id=SessionId(f"{index:032x}"),
                state=SessionState.BLOCKED if index % 2 else SessionState.RETAINED,
                created_at=created - timedelta(days=1),
                external_ref=None,
            )
        )
    _set_attributes(approved, relationship_ended_at=created.isoformat())
    _clock(monkeypatch, created.replace(year=created.year + 10))

    result = _purge(approved, sweep=True)

    assert result.sessions_purged == (approved.session_id,) and result.failed == ()
    assert len(result.retained) == 251 and len(result.skipped_blocked) == 250


def _copies(client: _Client, state: SessionState, count: int) -> list[str]:
    """Copias del expediente, creadas un día antes, en el estado pedido."""
    template = client.session()
    ids = []
    for index in range(1, count + 1):
        session_id = SessionId(f"{index:032x}")
        client.c.sessions.save(
            replace(
                template,
                session_id=session_id,
                state=state,
                created_at=template.created_at - timedelta(days=1, minutes=count - index),
                external_ref=None,
                attributes={},
            )
        )
        ids.append(session_id.value)
    return ids


def _cap(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    monkeypatch.setattr(purge_tenant_data, "SWEEP_READ_LIMIT", limit, raising=False)


def test_an_expired_file_behind_the_cap_is_purged_in_a_later_run(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = approved.session().created_at
    _copies(approved, SessionState.RETAINED, 5)
    _set_attributes(approved, relationship_ended_at=created.isoformat())
    _clock(monkeypatch, created.replace(year=created.year + 10))
    _cap(monkeypatch, 2)

    first = _purge(approved, sweep=True)
    assert first.sessions_purged == () and first.scan_limit_reached is True
    second = _purge(approved, sweep=True)
    assert second.sessions_purged == ()
    third = _purge(approved, sweep=True)

    assert third.sessions_purged == (approved.session_id,) and third.failed == ()


def test_a_dry_run_does_not_move_the_cursor(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = _copies(approved, SessionState.RETAINED, 4)
    _cap(monkeypatch, 2)

    def listed(**options: Any) -> list[str | None]:
        return [r["session_id"] for r in _purge(approved, sweep=True, **options).retained]

    assert listed(dry_run=True) == ids[:2] == listed(dry_run=True)
    assert listed() == ids[:2]
    assert listed(dry_run=True) == ids[2:] == listed()


def test_a_file_that_becomes_limited_during_the_run_is_reported_once(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    suspend(approved.c, approved.tenant)
    requested_long_ago(approved.c, approved.tenant)

    result = _purge(approved, sweep=True, shred_tenant_key=True)

    assert approved.session().state is SessionState.BLOCKED
    assert [r["session_id"] for r in result.retained] == [approved.session_id]
    assert result.skipped_blocked == ()


def _offboard(client: _Client, **options: Any) -> Any:
    """Baja de un comercio suspendido cuyo pedido ya tiene la antigüedad mínima."""
    suspend(client.c, client.tenant)
    requested_long_ago(client.c, client.tenant)
    return _purge(client, sweep=True, shred_tenant_key=True, **options)


@pytest.mark.parametrize("ended", [False, True])
@pytest.mark.parametrize(
    "state", [SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED]
)
def test_offboarding_keeps_the_key_while_a_decided_file_remains(
    approved: _Client, state: SessionState, ended: bool
) -> None:
    if ended:
        _set_attributes(approved, relationship_ended_at=datetime.now(UTC).isoformat())
    _force(approved, state)
    before = approved.session()

    dry = _offboard(approved, dry_run=True)
    assert dry.key_withheld is True and approved.session() == before

    result = _offboard(approved)

    assert result.key_withheld is True and result.key_shredded is False
    assert result.failed == ()
    assert result.as_dict()["key_withheld"] is True
    assert result.as_dict()["retained"] == [dict(r) for r in result.retained]
    if state is SessionState.BLOCKED:
        # Limitación sin pedido de borrado: no se toca (pendiente de decidir).
        assert approved.session() == before
    # La clave sigue disponible: los datos cifrados todavía se pueden leer.
    assert approved.c.keys.shred_tenant_key(approved.tenant) is True


def test_offboarding_after_the_period_purges_and_shreds(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = approved.session().created_at
    _set_attributes(approved, relationship_ended_at=created.isoformat())
    _clock(monkeypatch, created.replace(year=created.year + 10))

    assert _offboard(approved, dry_run=True).key_withheld is False
    result = _offboard(approved)

    assert result.sessions_purged == (approved.session_id,)
    assert result.key_withheld is False and result.key_shredded is True


def test_a_restricted_file_admits_no_second_decision(approved: _Client) -> None:
    _purge(approved)
    before = approved.session()
    trail = approved.c.sessions.audit_trail(approved.tenant, SessionId(approved.session_id))

    with pytest.raises(DomainError):
        approved.decide()

    assert approved.session() == before
    assert approved.c.sessions.audit_trail(approved.tenant, SessionId(approved.session_id)) == trail


def test_an_impossible_end_date_fails_that_file_and_the_sweep_goes_on(client: _Client) -> None:
    _approved(client)
    _set_attributes(client, relationship_ended_at="9999-12-31T00:00:00+00:00")
    _age(client, years=20)
    second = _Client(client.c, client.tenant)
    second.document("DOC_FRONT")
    other = _approved(second)
    _age(other, years=20)
    _set_attributes(other, relationship_ended_at=other.session().created_at.isoformat())

    result = _purge(client, sweep=True)

    assert result.failed == (client.session_id,)
    assert client.session().state is SessionState.RETAINED
    assert result.sessions_purged == (other.session_id,)


class _Prefixes:
    """Almacén cuyo `delete_prefix` trata el prefijo como carpeta, o no."""

    def __init__(self, real: Any, as_folder: bool) -> None:
        self._real, self._as_folder = real, as_folder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def delete_prefix(self, tenant_id: TenantId, prefix: str) -> int:
        folder = f"{prefix.rstrip('/')}/" if self._as_folder else prefix
        return int(self._real.delete_prefix(tenant_id, folder))


@pytest.mark.parametrize("as_folder", [False, True])
def test_the_erasure_does_not_depend_on_how_a_prefix_is_read(
    approved: _Client, as_folder: bool
) -> None:
    sid = approved.session_id
    for name in ("SELFIE-abc", "LIVENESS_REFERENCE-2", "LIVENESS_VIDEO"):
        approved.c.storage.put(approved.tenant, f"sessions/{sid}/{name}", b"bio")
    object.__setattr__(approved.c, "storage", _Prefixes(approved.c.storage, as_folder))

    result = _purge(approved)

    assert result.failed == () and result.objects_deleted == 5
    _assert_minimized(approved)


def test_a_storage_that_cannot_erase_a_slot_never_records_the_erasure(approved: _Client) -> None:
    error = OnboardingError("sin borrado por ranura")
    _interrupted_purge(approved, "storage", ("delete_session_slot", 1, error, False), sweep=False)

    session = approved.session()
    assert "biometrics_erased_at" not in session.attributes
    assert ArtifactSlot.SELFIE in [a.slot for a in session.artifacts]


@pytest.mark.parametrize("state", [SessionState.RETAINED, SessionState.DECIDED])
def test_offboarding_erases_the_biometrics_of_every_retained_file(
    approved: _Client, state: SessionState
) -> None:
    _force(approved, state)

    result = _offboard(approved)

    assert result.failed == () and result.sessions_purged == ()
    assert [r["session_id"] for r in result.retained] == [approved.session_id]
    assert result.key_withheld is True and result.key_shredded is False
    _assert_minimized(approved)
    claims = approved.c.idempotency.result_for(approved.tenant, CLAIMS_SCOPE, approved.session_id)
    assert claims is not None and claims["encrypted"] is not None


@pytest.mark.parametrize("state", [SessionState.RETAINED, SessionState.DECIDED])
def test_an_exempt_merchant_keeps_neither_files_nor_key_after_offboarding(
    approved: _Client, state: SessionState
) -> None:
    _configure(approved, jurisdiction="MX", retention={"regulated_entity": False})
    _force(approved, state)

    result = _offboard(approved)

    assert result.sessions_purged == (approved.session_id,)
    assert result.key_withheld is False and result.key_shredded is True
    assert approved.c.storage.object_count(approved.tenant) == 0


@pytest.mark.parametrize("by_tenant", [False, True])
def test_a_request_skipped_by_a_limitation_leaves_a_record(
    approved: _Client, by_tenant: bool
) -> None:
    session = approved.session()
    approved.c.sessions.save(session.block(), expected_version=session.version)
    before = approved.session()
    sid = SessionId(approved.session_id)
    events = len(approved.c.sessions.audit_trail(approved.tenant, sid))

    result = _offboard(approved) if by_tenant else _purge(approved)

    assert result.skipped_blocked == (approved.session_id,)
    assert approved.session() == before
    trail = approved.c.sessions.audit_trail(approved.tenant, sid)
    assert len(trail) == events + 1
    assert dict(trail[-1].attributes) == {"outcome": "skipped", "code": "OG_PROCESSING_RESTRICTED"}
    AuditChain(approved.tenant.value, approved.session_id, trail).verify()


def test_an_unsealed_decision_keeps_no_biometrics_after_a_request(approved: _Client) -> None:
    _force(approved, SessionState.DECIDED)
    before = approved.session()

    assert [r["session_id"] for r in _purge(approved, dry_run=True).retained] == [
        approved.session_id
    ]
    assert approved.session() == before

    result = _purge(approved)

    assert result.failed == () and result.sessions_purged == ()
    _assert_minimized(approved)


def _offboarding_record(client: _Client) -> Any:
    return client.c.idempotency.result_for(client.tenant, OFFBOARDING_SCOPE, client.tenant.value)


def test_a_withheld_key_is_recorded_and_only_a_repeated_offboarding_destroys_it(
    approved: _Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = approved.session().created_at
    _set_attributes(approved, relationship_ended_at=created.isoformat())
    limit = created.replace(year=created.year + 10)

    assert _offboard(approved).key_withheld is True
    record = _offboarding_record(approved)
    assert record["status"] == "pending" and record["reason"] == "OG_RETENTION_ACTIVE"
    assert record["purgeable_from"] == limit.isoformat()

    _clock(monkeypatch, limit)
    result = _offboard(approved)

    assert result.sessions_purged == (approved.session_id,) and result.key_shredded is True
    assert _offboarding_record(approved)["status"] == "completed"


def test_a_withheld_key_without_an_end_date_has_no_estimate(approved: _Client) -> None:
    _offboard(approved)

    assert _offboarding_record(approved)["purgeable_from"] is None


@pytest.mark.parametrize("status", ["pending", "closing"])
@pytest.mark.parametrize("scenario", ["no_sessions", "pending_expired", "active", "exempt"])
def test_the_sweep_never_destroys_the_key_of_an_active_tenant(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, scenario: str, status: str
) -> None:
    if scenario == "no_sessions":
        container: Container = request.getfixturevalue("container")
        tenant: TenantId = request.getfixturevalue("tenant")
        container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
        container.config.register_tenant(tenant)  # type: ignore[attr-defined]
    else:
        approved: _Client = request.getfixturevalue("approved")
        container, tenant = approved.c, approved.tenant
        created = approved.session().created_at
        _set_attributes(approved, relationship_ended_at=created.isoformat())
        if scenario == "exempt":
            _configure(approved, jurisdiction="MX", retention={"regulated_entity": False})
        if scenario == "pending_expired":
            assert _offboard(approved).key_withheld is True
            reactivate(container, tenant)
        _clock(monkeypatch, created.replace(year=created.year + 10))
    # El peor resto posible: activo, con la suspensión anotada y una baja de hace mucho.
    config = dict(container.config.get_tenant_config(tenant))
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {**config, "active": True, "suspension_id": "r1"}
    )
    long_ago = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    container.idempotency.record_result(
        tenant,
        OFFBOARDING_SCOPE,
        tenant.value,
        {
            "status": status,
            "suspension_id": "r1",
            "requested_at": long_ago,
            "closing_at": long_ago,
        },
    )
    failure = AssertionError("el barrido no destruye claves")
    object.__setattr__(
        container, "keys", _Cut(container.keys, "shred_tenant_key", 1, failure, False)
    )

    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=PRINCIPAL)
    )

    assert result.key_shredded is False and result.failed == ()
    if scenario != "no_sessions":
        assert len(result.sessions_purged) == 1
