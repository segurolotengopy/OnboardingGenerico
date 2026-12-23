"""Persistencia de Google con dobles de Firestore y GCS hechos a mano (sin el SDK)."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from onboarding_generico.adapters.gcp import persistence
from onboarding_generico.adapters.gcp.persistence import (
    FirestoreSessionRepository,
    GcsObjectStorage,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import (
    Capability,
    DocumentType,
    EventType,
    SessionState,
)
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import OnboardingSession, Step
from onboarding_generico.domain.value_objects import (
    FlowSpecRef,
    ObjectRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from onboarding_generico.errors import (
    AuditSequenceConflictError,
    ConcurrencyError,
    TenantIsolationError,
)

ACME = TenantId("acme")
OTRO = TenantId("otro")
SID = "0123456789abcdef0123456789abcdef"


class AlreadyExists(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


class Aborted(Exception):  # noqa: N818
    pass


class NotFound(Exception):  # noqa: N818
    pass


# ----------------------------------------------------------------------------
# Firestore falso
# ----------------------------------------------------------------------------


class _Snapshot:
    def __init__(self, ref: _Ref, data: dict[str, Any] | None) -> None:
        self.id = ref.id
        self.exists = data is not None
        self._data = data

    def to_dict(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._data)


class _Ref:
    def __init__(self, db: _FakeFirestore, path: str) -> None:
        self._db = db
        self.path = path
        self.id = path.rsplit("/", 1)[-1]

    def collection(self, name: str) -> _Collection:
        return _Collection(self._db, f"{self.path}/{name}")

    def get(self, transaction: _FakeTransaction | None = None) -> _Snapshot:
        if transaction is not None:
            transaction.note_read()
        return _Snapshot(self, self._db.docs.get(self.path))

    def create(self, data: dict[str, Any]) -> None:
        if self.path in self._db.docs:
            raise AlreadyExists(self.path)
        self._db.docs[self.path] = copy.deepcopy(data)

    def delete(self) -> None:
        self._db.docs.pop(self.path, None)


class _Query:
    def __init__(self, db: _FakeFirestore, collection: str) -> None:
        self._db = db
        self._collection = collection
        self._filters: list[tuple[str, str, Any]] = []
        self._order: str | None = None
        self._limit: int | None = None

    def where(self, field: str, op: str, value: Any) -> _Query:
        self._filters.append((field, op, value))
        return self

    def order_by(self, field: str) -> _Query:
        self._order = field
        return self

    def select(self, fields: list[str]) -> _Query:
        return self

    def limit(self, n: int) -> _Query:
        self._limit = n
        return self

    def stream(self) -> Iterator[_Snapshot]:
        prefix = self._collection + "/"
        rows = [
            (path, data)
            for path, data in self._db.docs.items()
            if path.startswith(prefix) and "/" not in path[len(prefix) :]
        ]
        for field, op, value in self._filters:
            rows = [
                (p, d) for p, d in rows if (d[field] == value if op == "==" else d[field] < value)
            ]
        order = self._order
        if order is not None:
            rows.sort(key=lambda row: row[1][order])
        if self._limit is not None:
            rows = rows[: self._limit]
        for path, data in rows:
            yield _Snapshot(_Ref(self._db, path), data)


class _Collection(_Query):
    def __init__(self, db: _FakeFirestore, path: str) -> None:
        super().__init__(db, path)
        self._path = path

    def document(self, doc_id: str) -> _Ref:
        return _Ref(self._db, f"{self._path}/{doc_id}")


class _FakeTransaction:
    def __init__(self, db: _FakeFirestore) -> None:
        self._db = db
        self.writes: list[tuple[_Ref, dict[str, Any]]] = []
        self.created: set[str] = set()

    def note_read(self) -> None:
        # Regla de Firestore: todas las lecturas van antes de cualquier escritura.
        assert not self.writes, "lectura después de una escritura en la transacción"

    def set(self, ref: _Ref, data: dict[str, Any], **kwargs: Any) -> None:
        assert not kwargs, "no se admite merge"
        self.writes.append((ref, data))

    def create(self, ref: _Ref, data: dict[str, Any]) -> None:
        self.created.add(ref.path)
        self.writes.append((ref, data))


class _FakeFirestore:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.runs = 0
        self.abort_times = 0
        self.always_abort = False
        self.before_commit: Callable[[], None] | None = None

    def collection(self, name: str) -> _Collection:
        return _Collection(self, name)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)

    def run(self, fn: Callable[[Any], None], tx: _FakeTransaction) -> None:
        """Imita `firestore.transactional`: reejecuta ante Aborted y aplica al final."""
        attempts = 0
        while True:
            attempts += 1
            self.runs += 1
            tx.writes = []
            tx.created = set()
            fn(tx)
            if self.always_abort and attempts >= 3:
                error = ValueError("exceeded 3 attempts")
                error.__cause__ = Aborted()
                raise error
            if self.abort_times > 0 or self.always_abort:
                self.abort_times = max(0, self.abort_times - 1)
                continue
            if self.before_commit is not None:
                hook, self.before_commit = self.before_commit, None
                hook()  # otro escritor confirma justo antes que esta transacción
            if any(path in self.docs for path in tx.created):
                raise AlreadyExists("create sobre un documento existente")  # al confirmar
            for ref, data in tx.writes:
                self.docs[ref.path] = copy.deepcopy(data)
            return


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> _FakeFirestore:
    fake = _FakeFirestore()
    monkeypatch.setattr(persistence, "firestore_client", lambda *a, **k: fake)
    monkeypatch.setattr(
        persistence,
        "firestore_transactional",
        lambda fn: lambda tx: fake.run(fn, tx),
    )
    return fake


@pytest.fixture()
def repo(db: _FakeFirestore) -> FirestoreSessionRepository:
    return FirestoreSessionRepository(Settings())


def _sid(n: int | str) -> str:
    return f"{n:0>32}" if isinstance(n, int) else "f" * 31 + "0"


def _session(tenant: TenantId = ACME, external_ref: str = "ext-1") -> OnboardingSession:
    return OnboardingSession.start(
        tenant_id=tenant,
        subject=SubjectRef("sujeto-1"),
        country="BO",
        document_type=next(iter(DocumentType)),
        tier="IAL2",
        spec_ref=FlowSpecRef(key="k", version="3", content_hash="sha256:" + "a" * 64),
        steps=(Step(step_id="liveness", capability=Capability.BIOMETRICS_LIVENESS),),
        ttl_seconds=3600,
        external_ref=external_ref,
    )


# ----------------------------------------------------------------------------
# Sesiones
# ----------------------------------------------------------------------------


def test_roundtrip_with_liveness_binding_and_root_fields(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session().bind_liveness_session("prov-sess", "rekognition")
    repo.save(session)
    assert repo.find(ACME, session.session_id) == session
    assert repo.get(ACME, session.session_id) == session
    stored = db.docs[f"tenants/acme/sessions/{session.session_id.value}"]
    assert set(stored) == {"state", "created_at", "external_ref", "version", "aggregate"}
    assert stored["state"] == str(session.state)
    assert stored["version"] == session.version
    assert stored["aggregate"]["attributes"]["liveness"]["consumed"] is False


def test_save_writes_inside_the_transaction_without_merge(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    repo.save(_session())
    assert db.runs == 1 and len(db.docs) == 1


def test_transaction_is_retried_and_remains_pure(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    db.abort_times = 2
    repo.save(_session(), expected_version=0)
    assert db.runs == 3 and len(db.docs) == 1


def test_find_missing_returns_none(repo: FirestoreSessionRepository) -> None:
    assert repo.find(ACME, SessionId(SID)) is None


def test_expected_version(repo: FirestoreSessionRepository) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    with pytest.raises(ConcurrencyError):
        repo.save(session, expected_version=0)
    newer = session.bind_liveness_session("p", "rekognition")
    repo.save(newer, expected_version=session.version)
    assert repo.get(ACME, session.session_id).version == newer.version
    repo.save(session)  # sin expected_version no se compara


def test_exhausted_retries_become_concurrency_error(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    db.always_abort = True
    with pytest.raises(ConcurrencyError):
        repo.save(_session())


def test_purged_session_keeps_empty_attributes(repo: FirestoreSessionRepository) -> None:
    session = replace(
        _session().bind_liveness_session("p", "rekognition"), state=SessionState.EXPIRED
    )
    repo.save(session)
    purged = session.purge()
    repo.save(purged)
    restored = repo.get(ACME, session.session_id)
    assert set(restored.attributes) == {"purged_at"}
    assert restored == purged


def test_tenant_isolation(repo: FirestoreSessionRepository) -> None:
    session = _session()
    repo.save(session)
    assert repo.find(OTRO, session.session_id) is None
    assert repo.find_by_external_ref(OTRO, "ext-1") is None
    assert repo.list_by_state(OTRO, session.state) == ()
    assert repo.list_session_ids(OTRO) == ()
    assert repo.find(ACME, session.session_id) == session


def test_list_by_state_orders_filters_and_limits(repo: FirestoreSessionRepository) -> None:
    base = _session()
    items = [
        replace(
            _session(external_ref=f"e{i}"),
            session_id=SessionId(_sid(i)),
            created_at=base.created_at + timedelta(minutes=i),
        )
        for i in (3, 1, 2)
    ]
    for item in items:
        repo.save(item)
    other_state = replace(
        _session(external_ref="x"),
        session_id=SessionId(_sid("x")),
        state=SessionState.EXPIRED,
    )
    repo.save(other_state)
    listed = repo.list_by_state(ACME, base.state)
    assert [s.session_id.value for s in listed] == [_sid(1), _sid(2), _sid(3)]
    assert len(repo.list_by_state(ACME, base.state, limit=2)) == 2
    cutoff = base.created_at + timedelta(minutes=2)
    older = repo.list_by_state(ACME, base.state, older_than=cutoff)
    assert [s.session_id.value for s in older] == [_sid(1)]
    assert repo.find_by_external_ref(ACME, "e2") == items[2]
    assert repo.find_by_external_ref(ACME, "inexistente") is None


# ----------------------------------------------------------------------------
# Auditoría
# ----------------------------------------------------------------------------


def _chain(count: int) -> AuditChain:
    chain = AuditChain("acme", SID)
    for i in range(count):
        chain.append(EventType.SESSION_CREATED, actor=f"a{i}", attributes={"n": i, "f": 1.0})
    return chain


def test_audit_trail_is_ordered_and_chain_is_valid(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    events = _chain(3).events
    for event in (events[2], events[0], events[1]):
        repo.append_audit_event(event)
    trail = repo.audit_trail(ACME, SessionId(SID))
    assert trail == events
    verify_chain(trail)  # lanza si la cadena está rota
    assert all(e.is_intact() for e in trail)
    stored = db.docs[f"tenants/acme/audit/{SID}-000000"]
    assert isinstance(stored["occurred_at"], str)
    assert isinstance(stored["attributes_json"], str)
    assert repo.audit_trail(OTRO, SessionId(SID)) == ()


def test_duplicate_sequence_is_a_conflict(repo: FirestoreSessionRepository) -> None:
    event = _chain(1).events[0]
    repo.append_audit_event(event)
    with pytest.raises(AuditSequenceConflictError):
        repo.append_audit_event(event)


def test_audit_event_of_another_tenant_is_rejected(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    repo.append_audit_event(_chain(1).events[0])
    db.docs[f"tenants/acme/audit/{SID}-000000"]["tenant_id"] = "otro"
    with pytest.raises(TenantIsolationError):
        repo.audit_trail(ACME, SessionId(SID))


def test_purge_marker_replaces_the_record_keeps_the_audit_and_holds_no_personal_data(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = replace(
        _session().bind_liveness_session("p", "rekognition"), state=SessionState.EXPIRED
    )
    repo.save(session)
    events = _session_chain(session, 2)
    repo.save_with_audit(session.purge(), events, expected_version=session.version)
    marker = repo.find(ACME, session.session_id)
    assert marker is not None and marker.state is SessionState.PURGED
    assert repo.find_by_external_ref(ACME, "ext-1") is None
    assert [s.session_id for s in repo.list_by_state(ACME, SessionState.PURGED)] == [
        session.session_id
    ]
    assert repo.list_by_state(ACME, SessionState.EXPIRED) == ()
    assert repo.audit_trail(ACME, session.session_id) == tuple(events)
    stored = json.dumps(db.docs[f"tenants/acme/sessions/{session.session_id.value}"], default=str)
    assert "sujeto-1" not in stored and "ext-1" not in stored and '"p"' not in stored


# ----------------------------------------------------------------------------
# GCS falso
# ----------------------------------------------------------------------------


class _Blob:
    def __init__(self, name: str, generation: int) -> None:
        self.name = name
        self.generation = generation


class _FakeBucket:
    def __init__(self, blobs: list[tuple[str, int]]) -> None:
        self.objects = list(blobs)
        self.vanished: set[tuple[str, int]] = set()
        self.list_calls: list[dict[str, Any]] = []
        self.signed: list[str] = []

    def list_blobs(self, prefix: str = "", versions: bool = False) -> list[_Blob]:
        self.list_calls.append({"prefix": prefix, "versions": versions})
        return [_Blob(n, g) for n, g in self.objects if n.startswith(prefix)]

    def delete_blob(self, name: str, generation: int | None = None) -> None:
        assert generation is not None, "se debe borrar por generación"
        if (name, generation) in self.vanished or (name, generation) not in self.objects:
            raise NotFound(name)
        self.objects.remove((name, generation))

    def blob(self, name: str) -> Any:
        bucket = self

        class _B:
            def generate_signed_url(self, **kwargs: Any) -> str:
                bucket.signed.append(name)
                return "https://example.invalid/u"

        return _B()


@pytest.fixture()
def storage(monkeypatch: pytest.MonkeyPatch) -> tuple[GcsObjectStorage, _FakeBucket]:
    bucket = _FakeBucket(
        [
            ("tenants/acme/s1/selfie", 1),
            ("tenants/acme/s1/selfie", 2),
            ("tenants/acme/s1/doc", 7),
            ("tenants/acme/s2/doc", 8),
            ("tenants/acmeX/s1/selfie", 3),
            ("tenants/otro/s1/selfie", 4),
        ]
    )

    class _Client:
        def bucket(self, name: str) -> _FakeBucket:
            return bucket

    monkeypatch.setattr(persistence, "storage_client", lambda project: _Client())
    return GcsObjectStorage(Settings(artifact_bucket="b")), bucket


def test_delete_prefix_deletes_every_generation_inside_the_tenant(
    storage: tuple[GcsObjectStorage, _FakeBucket],
) -> None:
    store, bucket = storage
    assert store.delete_prefix(ACME, "s1/") == 3
    assert bucket.list_calls[0] == {"prefix": "tenants/acme/s1/", "versions": True}
    remaining = {n for n, _ in bucket.objects}
    assert remaining == {"tenants/acme/s2/doc", "tenants/acmeX/s1/selfie", "tenants/otro/s1/selfie"}


def test_delete_prefix_cannot_leave_the_tenant(
    storage: tuple[GcsObjectStorage, _FakeBucket],
) -> None:
    store, bucket = storage
    assert store.delete_prefix(ACME, "tenants/otro/s1/") == 0
    assert store.delete_prefix(ACME, "../otro/") == 0
    assert ("tenants/otro/s1/selfie", 4) in bucket.objects
    assert bucket.list_calls[0]["prefix"].startswith("tenants/acme/")


def test_delete_prefix_tolerates_not_found_and_counts_only_deleted(
    storage: tuple[GcsObjectStorage, _FakeBucket],
) -> None:
    store, bucket = storage
    bucket.vanished.add(("tenants/acme/s1/selfie", 1))
    assert store.delete_prefix(ACME, "s1/") == 2


def test_presign_get_rejects_foreign_objects(
    storage: tuple[GcsObjectStorage, _FakeBucket],
) -> None:
    store, bucket = storage
    mine = ObjectRef.build(
        scheme="gs", bucket="b", key="tenants/acme/s1/doc", sha256="c" * 64, size_bytes=1
    )
    foreign = ObjectRef.build(
        scheme="gs", bucket="b", key="tenants/otro/s1/doc", sha256="c" * 64, size_bytes=1
    )
    assert store.presign_get(ACME, mine).startswith("https://")
    with pytest.raises(TenantIsolationError):
        store.presign_get(ACME, foreign)
    assert bucket.signed == ["tenants/acme/s1/doc"]


# ----------------------------------------------------------------------------
# Guardado atómico de sesión y auditoría
# ----------------------------------------------------------------------------


def _session_chain(session: OnboardingSession, count: int) -> list[Any]:
    chain = AuditChain(session.tenant_id.value, session.session_id.value)
    for i in range(count):
        chain.append(EventType.SESSION_CREATED, actor=f"a{i}", attributes={"n": i})
    return list(chain.events)


def test_save_with_audit_is_one_transaction_with_reads_before_writes(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    events = _session_chain(session, 2)
    repo.save_with_audit(session, events, expected_version=0)
    assert db.runs == 1
    sid = session.session_id.value
    assert f"tenants/acme/audit/{sid}-000000" in db.docs
    assert f"tenants/acme/audit/{sid}-000001" in db.docs
    assert repo.find(ACME, session.session_id) == session
    assert repo.audit_trail(ACME, session.session_id) == tuple(events)


def test_save_with_audit_transaction_is_retried_and_remains_pure(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    db.abort_times = 2
    repo.save_with_audit(session, _session_chain(session, 1), expected_version=0)
    assert db.runs == 3
    assert len(repo.audit_trail(ACME, session.session_id)) == 1


def test_save_with_audit_conflict_writes_nothing(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    events = _session_chain(session, 2)
    repo.save(session, expected_version=0)
    repo.append_audit_event(events[1])  # otro escritor ocupó la secuencia 1
    before = copy.deepcopy(db.docs)
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    with pytest.raises(AuditSequenceConflictError):
        repo.save_with_audit(advanced, events, expected_version=session.version)
    assert db.docs == before
    with pytest.raises(ConcurrencyError) as caught:
        repo.save_with_audit(advanced, [], expected_version=99)
    assert not isinstance(caught.value, AuditSequenceConflictError)
    assert db.docs == before


def test_already_exists_at_commit_is_rechained_and_retried(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    from onboarding_generico.application.pending_audit import PendingAudit

    session = _session()
    repo.save(session, expected_version=0)
    rival = _session_chain(session, 1)[0]
    db.before_commit = lambda: repo.append_audit_event(rival)
    audit = PendingAudit(repo, ACME, session.session_id)
    audit.append(EventType.STEP_COMPLETED, actor="x", attributes={})
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    chain = audit.commit(advanced, expected_version=session.version)
    assert len(chain) == 2
    trail = repo.audit_trail(ACME, session.session_id)
    assert [e.sequence for e in trail] == [0, 1]
    verify_chain(trail)
    assert repo.get(ACME, session.session_id) == advanced


def test_session_data_cannot_be_written_after_the_purge_marker(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    path = f"tenants/acme/idempotency/claims--{session.session_id.value}"
    data = {"encrypted": {"c": "secreto"}}
    advanced = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    events = _session_chain(session, 1)
    purged = session.transition_to(SessionState.EXPIRED).purge()
    repo.save(purged, expected_version=session.version)
    with pytest.raises(ConcurrencyError):
        repo.save_with_audit(advanced, events, expected_version=session.version, session_data=data)
    assert path not in db.docs
    repo.save_with_audit(advanced, events, session_data=data)  # sin versión: queda escrito
    assert db.docs[path] == {"result": data}


def test_a_stale_save_cannot_revive_a_purge_marker(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    repo.save(session, expected_version=0)
    cancelled = session.transition_to(SessionState.CANCELLED)
    repo.save(cancelled, expected_version=session.version)
    repo.save(cancelled.purge(), expected_version=cancelled.version)
    before = copy.deepcopy(db.docs)
    stale = session.start_step("liveness", persistence.ProviderRef("p", "1"))
    with pytest.raises(ConcurrencyError):
        repo.save_with_audit(stale, _session_chain(session, 1), expected_version=session.version)
    assert db.docs == before
