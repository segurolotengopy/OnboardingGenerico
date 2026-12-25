"""`DynamoDbSessionRepository` contra una tabla de DynamoDB hecha a mano (sin `boto3`)."""

from __future__ import annotations

import json
import operator
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import (
    MAX_AGGREGATE_BYTES,
    DynamoDbIdempotencyStore,
    DynamoDbSessionRepository,
)
from onboarding_generico.adapters.session_codec import SCHEMA_VERSION
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import (
    Capability,
    DocumentType,
    EventType,
    SessionState,
)
from onboarding_generico.domain.events import AuditChain, AuditEvent, verify_chain
from onboarding_generico.domain.session import EXPIRABLE_STATES, OnboardingSession, Step
from onboarding_generico.domain.value_objects import FlowSpecRef, SessionId, SubjectRef, TenantId
from onboarding_generico.errors import (
    AuditSequenceConflictError,
    ConcurrencyError,
    LockAcquisitionError,
    SessionNotFoundError,
    TenantIsolationError,
    ValidationError,
)

S1 = "a" * 32
S2 = "b" * 32
TENANT = TenantId("acme")
OTHER = TenantId("otro")


class _ClientError(Exception):
    """Doble de `botocore.exceptions.ClientError`: lleva `response["Error"]["Code"]`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _FakeTable:
    """Tabla con las únicas expresiones que usa el adaptador, interpretadas como texto."""

    def __init__(self, page_size: int = 2) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.page_size = page_size
        self.queries: list[dict[str, Any]] = []
        self.puts: list[dict[str, Any]] = []

    def get_item(self, **kw: Any) -> dict[str, Any]:
        assert kw["ConsistentRead"] is True
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, **kw: Any) -> dict[str, Any]:
        self.puts.append(kw)
        item = kw["Item"]
        key = (item["PK"], item["SK"])
        cond = kw.get("ConditionExpression")
        current = self.items.get(key)
        if cond == "attribute_not_exists(SK)" and current is not None:
            raise _ClientError("ConditionalCheckFailedException")
        if cond is not None and cond.startswith("#"):
            attr, value = re.fullmatch(r"(#\w+) = (:\w+)", cond).groups()  # type: ignore[union-attr]
            name = kw["ExpressionAttributeNames"][attr]
            if current is None or current[name] != kw["ExpressionAttributeValues"][value]:
                raise _ClientError("ConditionalCheckFailedException")
        else:
            # Una palabra reservada sin alias haría fallar la expresión en DynamoDB real.
            assert cond is None or "version" not in cond
        assert not any(isinstance(v, float) for v in item.values())
        self.items[key] = dict(item)
        return {}

    def delete_item(self, **kw: Any) -> dict[str, Any]:
        key = (kw["Key"]["PK"], kw["Key"]["SK"])
        if kw.get("ConditionExpression") == "attribute_exists(SK)" and key not in self.items:
            raise _ClientError("ConditionalCheckFailedException")
        self.items.pop(key, None)
        return {}

    def query(self, **kw: Any) -> dict[str, Any]:
        self.queries.append(kw)
        expr: str = kw["KeyConditionExpression"]
        assert isinstance(expr, str)
        names = kw.get("ExpressionAttributeNames", {})
        values = kw["ExpressionAttributeValues"]
        index = kw.get("IndexName")
        pk_attr, sk_attr = (index + "PK", index + "SK") if index else ("PK", "SK")
        matches = re.findall(r"(#?\w+) = (:\w+)", expr)
        pk_value = values[matches[0][1]]
        rows = [i for i in self.items.values() if i.get(pk_attr) == pk_value]
        if m := re.search(r"begins_with\(SK, (:\w+)\)", expr):
            rows = [i for i in rows if str(i[sk_attr]).startswith(values[m.group(1)])]
        elif m := re.search(r"(#\w+) BETWEEN (:\w+) AND (:\w+)", expr):
            assert names[m.group(1)] == sk_attr
            low, high = values[m.group(2)], values[m.group(3)]
            # Como DynamoDB: un rango invertido es un error, no un resultado vacío.
            if low > high:
                raise _ClientError("ValidationException")
            rows = [i for i in rows if low <= str(i[sk_attr]) <= high]
        elif m := re.search(r"(#\w+) ([<>]) (:\w+)", expr):
            assert names[m.group(1)] == sk_attr
            compare = operator.lt if m.group(2) == "<" else operator.gt
            rows = [i for i in rows if compare(str(i[sk_attr]), values[m.group(3)])]
        elif len(matches) > 1:
            rows = [i for i in rows if i.get(sk_attr) == values[matches[1][1]]]
        rows.sort(key=lambda i: str(i[sk_attr]), reverse=not kw.get("ScanIndexForward", True))
        start = 0
        if "ExclusiveStartKey" in kw:
            ks = kw["ExclusiveStartKey"]
            start = (
                next(n for n, r in enumerate(rows) if (r["PK"], r["SK"]) == (ks["PK"], ks["SK"]))
                + 1
            )
        size = min(self.page_size, kw.get("Limit", self.page_size))
        page = rows[start : start + size]
        # GSI4 y GSI5 son `KEYS_ONLY`: el índice no entrega el resto del ítem.
        keys_only = index in ("GSI4", "GSI5")
        keys = ("PK", "SK", f"{index}PK", f"{index}SK")
        out: dict[str, Any] = {
            "Items": [{k: r[k] for k in keys} if keys_only else dict(r) for r in page]
        }
        if start + size < len(rows) and len(page) == size:
            out["LastEvaluatedKey"] = {"PK": page[-1]["PK"], "SK": page[-1]["SK"]}
        return out


class _FakeResource:
    def __init__(self, table: _FakeTable) -> None:
        self.table = table

    def Table(self, name: str) -> _FakeTable:  # noqa: N802 - nombre de la API de boto3
        return self.table


@pytest.fixture()
def table(monkeypatch: pytest.MonkeyPatch) -> _FakeTable:
    fake = _FakeTable()
    monkeypatch.setattr(persistence, "resource", lambda service, region: _FakeResource(fake))
    return fake


@pytest.fixture()
def repo(table: _FakeTable) -> DynamoDbSessionRepository:
    return DynamoDbSessionRepository(Settings())


def _session(
    tenant: TenantId = TENANT, ext: str | None = "ext-1", created: datetime | None = None
) -> OnboardingSession:
    session = OnboardingSession.start(
        tenant_id=tenant,
        subject=SubjectRef("sujeto-1"),
        country="BO",
        document_type=next(iter(DocumentType)),
        tier="IAL2",
        spec_ref=FlowSpecRef(key="k", version="3", content_hash="sha256:" + "a" * 64),
        steps=(Step(step_id="liveness", capability=Capability.BIOMETRICS_LIVENESS),),
        ttl_seconds=3600,
        external_ref=ext,
    )
    return replace(session, created_at=created) if created else session


def test_session_is_one_item_with_the_final_shape(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    session = _session(created=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    repo.save(session, expected_version=0)
    (item,) = table.items.values()
    assert item["PK"] == "TENANT#acme"
    assert item["SK"] == f"SESSION#{session.session_id.value}"
    assert "expires_at" not in item  # atributo de TTL de la tabla
    assert item["session_expires_at"] == session.expires_at.isoformat()  # type: ignore[union-attr]
    assert item["created_at"] == "2026-01-01T12:00:00+00:00"
    assert item["GSI1PK"] == f"TENANT#acme#STATE#{session.state}"
    assert item["GSI1SK"].startswith("2026-01-01T12:00:00.000000Z#")
    assert (item["GSI2PK"], item["GSI2SK"]) == ("TENANT#acme#EXTREF", "ext-1")
    assert json.loads(item["aggregate"])["schema"] == SCHEMA_VERSION
    assert item["version"] == session.version and item["state"] == str(session.state)


def test_find_get_roundtrip_and_tenant_scope(repo: DynamoDbSessionRepository) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    assert repo.find(TENANT, session.session_id) == session
    assert repo.get(TENANT, session.session_id) == session
    assert repo.find(OTHER, session.session_id) is None
    with pytest.raises(SessionNotFoundError):
        repo.get(OTHER, session.session_id)


def test_optimistic_locking(repo: DynamoDbSessionRepository) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    with pytest.raises(ConcurrencyError):
        repo.save(session, expected_version=0)
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    repo.save(advanced, expected_version=session.version)
    with pytest.raises(ConcurrencyError):
        repo.save(advanced, expected_version=session.version)
    assert repo.get(TENANT, session.session_id).version == advanced.version


def test_oversized_aggregate_is_a_validation_error(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    big = replace(_session(), attributes={"blob": "x" * (MAX_AGGREGATE_BYTES + 1)})
    with pytest.raises(ValidationError):
        repo.save(big)
    assert table.items == {}


def test_list_by_state_paginates_orders_and_filters(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    sessions = [_session(ext=f"e{n}", created=base + timedelta(hours=n)) for n in range(5)]
    for s in sessions:
        repo.save(s)
    repo.save(_session(OTHER, ext="x", created=base))  # otro inquilino: no aparece
    found = repo.list_by_state(TENANT, sessions[0].state, limit=4)
    assert [s.session_id for s in found] == [s.session_id for s in sessions[:4]]
    assert len(table.queries) >= 2  # varias páginas
    older = repo.list_by_state(TENANT, sessions[0].state, older_than=base + timedelta(hours=2))
    assert [s.external_ref for s in older] == ["e0", "e1"]  # estricto: e2 no entra
    assert repo.list_by_state(TENANT, SessionState.PURGED) == ()
    assert repo.list_by_state(TENANT, sessions[0].state, limit=0) == ()


def test_list_by_state_drops_stale_index_entries(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    session = _session()
    repo.save(session)
    key = ("TENANT#acme", f"SESSION#{session.session_id.value}")
    stale = dict(table.items[key])
    table.items[key] = stale  # índice viejo; la relectura lo contradice
    moved = json.loads(stale["aggregate"])
    moved["state"] = str(SessionState.PURGED)
    table.items[key]["aggregate"] = json.dumps(moved)
    assert repo.list_by_state(TENANT, session.state) == ()


def test_find_by_external_ref(repo: DynamoDbSessionRepository) -> None:
    session = _session(ext="ref-9")
    repo.save(session)
    repo.save(_session(OTHER, ext="ref-9"))
    assert repo.find_by_external_ref(TENANT, "ref-9") == session
    assert repo.find_by_external_ref(TENANT, "nada") is None
    assert repo.find_by_external_ref(OTHER, "ref-9") is not None


def _chain(sid: str, tenant: str = "acme", n: int = 5) -> list[AuditEvent]:
    chain = AuditChain(tenant, sid)
    for i in range(n):
        chain.append(
            event_type=next(iter(EventType)), actor="sistema", attributes={"n": i, "r": 0.1 + 0.2}
        )
    return list(chain.events)


def test_audit_trail_is_ordered_paginated_and_intact(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    events = _chain(S1, n=12)
    for event in reversed(events):  # fuera de orden: la clave ordena por secuencia
        repo.append_audit_event(event)
    for event in _chain(S2, n=2):
        repo.append_audit_event(event)
    trail = repo.audit_trail(TENANT, SessionId(S1))
    assert trail == tuple(events)
    verify_chain(trail)  # lanza si la cadena no es válida
    assert all(e.is_intact() for e in trail)
    assert any(k[1] == f"AUDIT#{S1}#0000000011" for k in table.items)
    audit_item = table.items[("TENANT#acme", f"AUDIT#{S1}#0000000000")]
    assert audit_item["occurred_at"] == events[0].occurred_at.isoformat()
    assert isinstance(audit_item["attributes_json"], str)
    assert repo.audit_trail(OTHER, SessionId(S1)) == ()


def test_same_sequence_conflicts(repo: DynamoDbSessionRepository) -> None:
    first = _chain(S1, n=1)[0]
    repo.append_audit_event(first)
    rival = AuditEvent.create(
        tenant_id="acme", session_id=S1, event_type=first.event_type, actor="otro"
    )
    assert rival.sequence == first.sequence
    with pytest.raises(AuditSequenceConflictError):
        repo.append_audit_event(rival)
    assert len(repo.audit_trail(TENANT, SessionId(S1))) == 1


def test_purge_marker_replaces_the_record_keeps_the_audit_and_holds_no_personal_data(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = replace(_session(), state=SessionState.EXPIRED)
    repo.save(session)
    events = _chain(session.session_id.value, n=2)
    repo.save_with_audit(session.purge(), events, expected_version=session.version)
    marker = repo.find(TENANT, session.session_id)
    assert marker is not None and marker.state is SessionState.PURGED
    assert repo.find_by_external_ref(TENANT, "ext-1") is None
    assert [s.session_id for s in repo.list_by_state(TENANT, SessionState.PURGED)] == [
        session.session_id
    ]
    assert repo.list_by_state(TENANT, SessionState.EXPIRED) == ()
    assert repo.audit_trail(TENANT, session.session_id) == tuple(events)
    (header,) = [i for k, i in table.items.items() if k[1].startswith("SESSION#")]
    stored = json.dumps(header)
    assert "sujeto-1" not in stored and "ext-1" not in stored
    assert "GSI2PK" not in header  # el índice por referencia externa queda limpio


def test_list_session_ids_only_headers_and_paginated(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    sessions = [_session(ext=f"e{n}") for n in range(4)]
    for s in sessions:
        repo.save(s)
        table.items[("TENANT#acme", f"SESSION#{s.session_id.value}#STEP#liveness")] = {
            "PK": "TENANT#acme",
            "SK": f"SESSION#{s.session_id.value}#STEP#liveness",
        }
    ids = repo.list_session_ids(TENANT)
    assert sorted(i.value for i in ids) == sorted(s.session_id.value for s in sessions)
    assert len(repo.list_session_ids(TENANT, limit=3)) == 3


def test_foreign_document_is_never_interpreted(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    session = _session()
    repo.save(session)
    (key,) = table.items
    doc = json.loads(table.items[key]["aggregate"])
    doc["tenant_id"] = "otro"
    table.items[key]["aggregate"] = json.dumps(doc)
    with pytest.raises(TenantIsolationError):
        repo.find(TENANT, session.session_id)


# ----------------------------------------------------------------------------
# Guardado atómico de sesión y auditoría (`TransactWriteItems`)
# ----------------------------------------------------------------------------


def _plain(typed: dict[str, Any]) -> dict[str, Any]:
    """Deshace el formato de bajo nivel: falla si algún valor no viene tipado."""
    out: dict[str, Any] = {}
    for name, value in typed.items():
        ((kind, raw),) = value.items()
        out[name] = int(raw) if kind == "N" else _plain(raw) if kind == "M" else raw
    return out


class _FakeLowLevelClient:
    """Cliente de bajo nivel: valida todas las condiciones y aplica todo o nada."""

    def __init__(self, table: _FakeTable) -> None:
        self.table = table
        self.calls: list[list[dict[str, Any]]] = []

    def transact_write_items(self, *, TransactItems: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        self.calls.append(TransactItems)
        codes: list[str] = []
        puts: list[dict[str, Any]] = []
        updates: list[tuple[tuple[str, str], Any]] = []
        for entry in TransactItems:
            if "Update" in entry:
                update = entry["Update"]
                assert update["UpdateExpression"] == "SET #r = :r"
                key = _plain(update["Key"])
                values = _plain(update["ExpressionAttributeValues"])
                updates.append(((key["PK"], key["SK"]), values[":r"]))
                codes.append("None")
                continue
            put = entry["Put"]
            item = _plain(put["Item"])
            current = self.table.items.get((item["PK"], item["SK"]))
            cond = put.get("ConditionExpression")
            failed = False
            if cond == "attribute_not_exists(SK)":
                failed = current is not None
            elif cond is not None:
                assert cond == "#v = :v"
                name = put["ExpressionAttributeNames"]["#v"]
                values = _plain(put["ExpressionAttributeValues"])
                failed = current is None or current[name] != values[":v"]
            codes.append("ConditionalCheckFailed" if failed else "None")
            puts.append(item)
        if "ConditionalCheckFailed" in codes:
            error = _ClientError("TransactionCanceledException")
            error.response["CancellationReasons"] = [{"Code": c} for c in codes]
            raise error
        for item in puts:
            self.table.items[(item["PK"], item["SK"])] = item
        for key, result in updates:
            self.table.items[key] = {"result": result}
        return {}


@pytest.fixture()
def low_level(monkeypatch: pytest.MonkeyPatch, table: _FakeTable) -> _FakeLowLevelClient:
    fake = _FakeLowLevelClient(table)
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    return fake


def test_save_with_audit_writes_header_first_and_one_put_per_event(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    events = _chain(session.session_id.value, n=2)
    repo.save_with_audit(session, events, expected_version=0)
    (items,) = low_level.calls
    assert [e["Put"]["Item"]["SK"]["S"] for e in items] == [
        f"SESSION#{session.session_id.value}",
        f"AUDIT#{session.session_id.value}#0000000000",
        f"AUDIT#{session.session_id.value}#0000000001",
    ]
    assert items[0]["Put"]["ConditionExpression"] == "attribute_not_exists(SK)"
    assert all(e["Put"]["ConditionExpression"] == "attribute_not_exists(SK)" for e in items[1:])
    assert repo.find(TENANT, session.session_id) == session
    trail = repo.audit_trail(TENANT, session.session_id)
    verify_chain(trail)
    assert trail == tuple(events)


def test_save_with_audit_version_condition_uses_the_alias(
    repo: DynamoDbSessionRepository, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    repo.save_with_audit(
        advanced, _chain(session.session_id.value, n=1), expected_version=session.version
    )
    header = low_level.calls[0][0]["Put"]
    assert header["ConditionExpression"] == "#v = :v"
    assert header["ExpressionAttributeNames"] == {"#v": "version"}
    assert header["ExpressionAttributeValues"] == {":v": {"N": str(session.version)}}


def test_cancellation_at_position_zero_is_a_concurrency_error_and_writes_nothing(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    before = dict(table.items)
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    with pytest.raises(ConcurrencyError) as caught:
        repo.save_with_audit(advanced, _chain(session.session_id.value, n=2), expected_version=99)
    assert not isinstance(caught.value, AuditSequenceConflictError)
    assert table.items == before


def test_cancellation_at_position_one_is_an_audit_sequence_conflict_and_writes_nothing(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    events = _chain(session.session_id.value, n=2)
    repo.append_audit_event(events[0])  # otro escritor ocupó la secuencia 0
    before = dict(table.items)
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    with pytest.raises(AuditSequenceConflictError):
        repo.save_with_audit(advanced, events, expected_version=session.version)
    assert table.items == before
    assert repo.get(TENANT, session.session_id) == session


def test_save_with_audit_without_events_is_a_plain_save(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save_with_audit(session, (), expected_version=0)
    assert low_level.calls == []
    assert repo.find(TENANT, session.session_id) == session


def test_more_than_99_events_is_a_validation_error(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    with pytest.raises(ValidationError):
        repo.save_with_audit(session, _chain(session.session_id.value, n=100))
    assert table.items == {} and low_level.calls == []
    repo.save_with_audit(session, _chain(session.session_id.value, n=99))
    assert len(low_level.calls[0]) == 100


def test_session_data_takes_one_event_slot(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    data = {"encrypted": {"x": "y"}}
    with pytest.raises(ValidationError) as caught:
        repo.save_with_audit(session, _chain(session.session_id.value, n=99), session_data=data)
    assert caught.value.details["max_events"] == 98
    assert table.items == {} and low_level.calls == []
    repo.save_with_audit(session, _chain(session.session_id.value, n=98), session_data=data)
    assert len(low_level.calls[0]) == 100


def test_transaction_conflict_reason_is_a_concurrency_error(
    repo: DynamoDbSessionRepository, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    error = _ClientError("TransactionCanceledException")
    error.response["CancellationReasons"] = [{"Code": "TransactionConflict"}, {"Code": "None"}]

    def boom(**_kw: Any) -> None:
        raise error

    low_level.transact_write_items = boom  # type: ignore[method-assign,assignment]
    with pytest.raises(ConcurrencyError) as caught:
        repo.save_with_audit(session, _chain(session.session_id.value, n=1), expected_version=0)
    assert not isinstance(caught.value, AuditSequenceConflictError)


def test_transaction_conflict_exception_in_save_is_a_concurrency_error(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    def boom(**_kw: Any) -> None:
        raise _ClientError("TransactionConflictException")

    table.put_item = boom  # type: ignore[method-assign,assignment]
    with pytest.raises(ConcurrencyError):
        repo.save(_session(), expected_version=0)


def test_save_with_audit_rejects_events_of_another_session_or_tenant_before_calling_aws(
    repo: DynamoDbSessionRepository, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    with pytest.raises(ValidationError):
        repo.save_with_audit(session, _chain("c" * 32, n=1))
    with pytest.raises(TenantIsolationError):
        repo.save_with_audit(session, _chain(session.session_id.value, tenant="otro", n=1))
    assert low_level.calls == []


def test_append_audit_event_translates_a_transaction_conflict(
    repo: DynamoDbSessionRepository, table: _FakeTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    def conflict(**kw: Any) -> None:
        raise _ClientError("TransactionConflictException")

    monkeypatch.setattr(table, "put_item", conflict)
    chain = AuditChain(TENANT.value, S1, ())
    event = chain.append(EventType.PURGE_REQUESTED, actor="svc", attributes={})
    with pytest.raises(ConcurrencyError):
        repo.append_audit_event(event)


def test_session_data_cannot_be_written_after_the_purge_marker(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    key = ("TENANT#acme", f"IDEM#claims#{session.session_id.value}")
    data = {"encrypted": {"c": "secreto"}}
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    purged = session.transition_to(SessionState.EXPIRED).purge()
    repo.save(purged, expected_version=session.version)
    with pytest.raises(ConcurrencyError):
        repo.save_with_audit(advanced, [], expected_version=session.version, session_data=data)
    assert key not in table.items
    repo.save_with_audit(advanced, [], session_data=data)  # sin versión: queda escrito
    assert table.items[key]["result"] == data


def test_a_stale_save_cannot_revive_a_purge_marker(
    repo: DynamoDbSessionRepository, table: _FakeTable, low_level: _FakeLowLevelClient
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    cancelled = session.transition_to(SessionState.CANCELLED)
    repo.save(cancelled, expected_version=session.version)
    repo.save(cancelled.purge(), expected_version=cancelled.version)
    before = dict(table.items)
    stale = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    with pytest.raises(ConcurrencyError):
        repo.save_with_audit(
            stale, _chain(session.session_id.value, n=1), expected_version=session.version
        )
    assert table.items == before


# ----------------------------------------------------------------------------
# Listado por titular (GSI4)
# ----------------------------------------------------------------------------


def _header(table: _FakeTable, session: OnboardingSession) -> dict[str, Any]:
    pk = f"TENANT#{session.tenant_id.value}"
    return table.items[(pk, f"SESSION#{session.session_id.value}")]


def test_subject_index_attributes_are_written_with_the_session(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    session = _session(created=datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    repo.save(session, expected_version=0)
    header = _header(table, session)
    assert header["GSI4PK"] == "TENANT#acme#SUBJECT#sujeto-1"
    assert header["GSI4SK"] == f"2026-01-01T12:00:00.000000Z#{session.session_id.value}"


def test_list_by_subject_reads_every_index_page(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    sessions = [_session(created=base + timedelta(hours=n)) for n in range(5)]
    for session in reversed(sessions):
        repo.save(session)
    assert repo.list_by_subject(TENANT, SubjectRef("sujeto-1")) == tuple(sessions)
    assert [q["IndexName"] for q in table.queries] == ["GSI4"] * 3
    assert all("Limit" not in q for q in table.queries)


@pytest.mark.parametrize("path", ["save", "save_with_audit"])
def test_purging_removes_the_subject_index_attributes(
    repo: DynamoDbSessionRepository,
    table: _FakeTable,
    low_level: _FakeLowLevelClient,
    path: str,
) -> None:
    session = replace(_session(), state=SessionState.EXPIRED)
    repo.save(session)
    assert "GSI4PK" in _header(table, session)
    purged = session.purge()
    if path == "save":
        repo.save(purged, expected_version=session.version)
    else:
        events = _chain(session.session_id.value, n=1)
        repo.save_with_audit(purged, events, expected_version=session.version)
    header = _header(table, session)
    assert "GSI4PK" not in header and "GSI4SK" not in header
    assert repo.list_by_subject(TENANT, SubjectRef("sujeto-1")) == ()


def test_stale_or_tampered_index_entries_are_not_returned(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    mine = _session()
    other_subject = replace(_session(), subject=SubjectRef("sujeto-2"))
    other_tenant = _session(OTHER)
    purged = replace(_session(), state=SessionState.PURGED)
    for session in (mine, other_subject, other_tenant, purged):
        repo.save(session)
    # El índice miente: entradas ajenas, o ya purgadas, bajo la clave del titular pedido.
    key = "TENANT#acme#SUBJECT#sujeto-1"
    for session in (other_subject, other_tenant, purged):
        header = _header(table, session)
        header["GSI4PK"] = key
        header["GSI4SK"] = header["GSI1SK"]
    assert repo.list_by_subject(TENANT, SubjectRef("sujeto-1")) == (mine,)


@pytest.mark.parametrize(
    "hostile",
    [
        "sujeto-1#",
        "#sujeto-1",
        "sujeto-1#SUBJECT#sujeto-1",
        "x#TENANT#otro#SUBJECT#sujeto-9",
        "TENANT#otro#SUBJECT#sujeto-9",
        "sujeto-",
        "*",
    ],
)
def test_hostile_subject_ref_cannot_reach_another_key(
    repo: DynamoDbSessionRepository, table: _FakeTable, hostile: str
) -> None:
    repo.save(_session())
    repo.save(replace(_session(OTHER), subject=SubjectRef("sujeto-9")))
    assert repo.list_by_subject(TENANT, SubjectRef(hostile)) == ()
    (query,) = table.queries
    assert query["ExpressionAttributeValues"] == {":pk": f"TENANT#acme#SUBJECT#{hostile}"}
    own = replace(_session(), subject=SubjectRef(hostile))
    repo.save(own)
    assert repo.list_by_subject(TENANT, SubjectRef(hostile)) == (own,)


# ----------------------------------------------------------------------------
# Reserva de claves de idempotencia
# ----------------------------------------------------------------------------


def test_reserve_is_false_only_when_the_key_exists(table: _FakeTable) -> None:
    store = DynamoDbIdempotencyStore(Settings())
    assert store.reserve(TENANT, "session", "k1") is True
    assert store.reserve(TENANT, "session", "k1") is False


@pytest.mark.parametrize(
    "code", ["AccessDeniedException", "ProvisionedThroughputExceededException"]
)
def test_reserve_does_not_hide_other_errors(
    table: _FakeTable, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    def fail(**kw: Any) -> None:
        raise _ClientError(code)

    monkeypatch.setattr(table, "put_item", fail)
    with pytest.raises(_ClientError):
        DynamoDbIdempotencyStore(Settings()).reserve(TENANT, "session", "k1")


class _LockTable:
    """Tabla de cerrojos: clave solo `PK` y las condiciones del adaptador, como texto.

    Con `retried`, cada `put_item` se aplica y se repite igual, como el reintento del SDK
    cuando se pierde la respuesta.
    """

    def __init__(self, error: str | None = None, *, retried: bool = False) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.error = error
        self.retried = retried

    def Table(self, name: str) -> _LockTable:  # noqa: N802 - nombre de la API de boto3
        return self

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get(kw["Key"]["PK"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, **kw: Any) -> None:
        if self.error:
            raise _ClientError(self.error)
        self._put(**kw)
        if self.retried:
            self._put(**kw)

    def _put(self, **kw: Any) -> None:
        condition = re.fullmatch(
            r"attribute_not_exists\(PK\) OR expires_at (<=?) :now( OR fence_token = :t)?",
            kw["ConditionExpression"],
        )
        assert condition
        expired = {"<": operator.lt, "<=": operator.le}[condition.group(1)]
        values = kw["ExpressionAttributeValues"]
        current = self.items.get(kw["Item"]["PK"])
        if (
            current
            and not expired(current["expires_at"], values[":now"])
            and not (condition.group(2) and current["fence_token"] == values[":t"])
        ):
            raise _ClientError("ConditionalCheckFailedException")
        self.items[kw["Item"]["PK"]] = dict(kw["Item"])

    def delete_item(self, **kw: Any) -> None:
        if self.error:
            raise _ClientError(self.error)
        assert kw["ConditionExpression"] == "fence_token = :t"
        current = self.items.get(kw["Key"]["PK"])
        if not current or current["fence_token"] != kw["ExpressionAttributeValues"][":t"]:
            raise _ClientError("ConditionalCheckFailedException")
        del self.items[kw["Key"]["PK"]]


@pytest.mark.parametrize(
    "code", ["AccessDeniedException", "ProvisionedThroughputExceededException"]
)
@pytest.mark.parametrize("operation", ["acquire", "release"])
def test_lock_store_errors_propagate(
    monkeypatch: pytest.MonkeyPatch, code: str, operation: str
) -> None:
    table = _LockTable(error=code)
    monkeypatch.setattr(persistence, "resource", lambda service, region: table)
    lock = persistence.DynamoDbMutexLock(Settings())

    with pytest.raises(_ClientError) as caught:
        if operation == "acquire":
            lock.acquire(TENANT, "purge")
        else:
            lock.release(TENANT, "purge", "testigo")
    assert caught.value.response["Error"]["Code"] == code


def test_the_lock_can_be_taken_at_the_second_it_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _LockTable()
    monkeypatch.setattr(persistence, "resource", lambda service, region: table)
    now = {"value": 1000.0}
    monkeypatch.setattr("time.time", lambda: now["value"])
    lock = persistence.DynamoDbMutexLock(Settings())
    first = lock.acquire(TENANT, "purge", ttl_seconds=10)

    now["value"] = 1009.0
    with pytest.raises(LockAcquisitionError):
        lock.acquire(TENANT, "purge")
    now["value"] = 1010.0
    assert lock.acquire(TENANT, "purge") != first


def test_a_retried_acquire_keeps_the_lock_it_already_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = _LockTable(retried=True)
    monkeypatch.setattr(persistence, "resource", lambda service, region: table)
    lock = persistence.DynamoDbMutexLock(Settings())

    token = lock.acquire(TENANT, "purge")

    assert lock.release(TENANT, "purge", token) is True


def test_only_expirable_states_are_in_the_expiry_index(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    session = _session()
    assert session.expires_at is not None

    def _keys() -> tuple[Any, Any]:
        (item,) = table.items.values()
        return item.get("GSI5PK"), item.get("GSI5SK")

    present = (
        "TENANT#acme#OVERDUE",
        f"{persistence._sortable(session.expires_at)}#{session.session_id.value}",
    )
    for state in sorted(SessionState):
        repo.save(replace(session, state=state))
        assert _keys() == (present if state in EXPIRABLE_STATES else (None, None)), state
        repo.save(replace(session, state=SessionState.AWAITING_SUBJECT))
        assert _keys() == present
    repo.save(replace(session, expires_at=None))
    assert _keys() == (None, None)


def test_the_expiry_listing_queries_only_the_sparse_index_of_the_tenant(
    repo: DynamoDbSessionRepository, table: _FakeTable
) -> None:
    now = datetime(2026, 3, 1, tzinfo=UTC)
    for tenant in (TENANT, TENANT, TENANT, OTHER):
        repo.save(replace(_session(tenant), expires_at=now - timedelta(minutes=1)))

    first = repo.list_overdue(TENANT, now=now, limit=3)
    repo.list_overdue(TENANT, now=now, after=first[0])

    assert len(first) == 3 and len(table.queries) == 3  # páginas de 2 elementos
    for query in table.queries:
        assert query["IndexName"] == "GSI5"
        assert query["ExpressionAttributeNames"] == {"#pk": "GSI5PK", "#sk": "GSI5SK"}
        assert query["ExpressionAttributeValues"][":pk"] == "TENANT#acme#OVERDUE"
