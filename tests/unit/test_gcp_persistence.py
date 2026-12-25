"""Persistencia de Google con dobles de Firestore y GCS hechos a mano (sin el SDK)."""

from __future__ import annotations

import copy
import io
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from gcp_firestore_fake import AlreadyExists, NotFound
from gcp_firestore_fake import FakeFirestore as _FakeFirestore

from onboarding_generico.adapters.gcp import _client, persistence
from onboarding_generico.adapters.gcp.persistence import (
    FirestoreSessionRepository,
    GcsObjectStorage,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import (
    ArtifactSlot,
    Capability,
    DocumentType,
    EventType,
    SessionState,
)
from onboarding_generico.domain.events import AuditChain, verify_chain
from onboarding_generico.domain.session import EXPIRABLE_STATES, OnboardingSession, Step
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
    ConfigurationError,
    ObjectNotFoundError,
    OnboardingError,
    TenantIsolationError,
)
from onboarding_generico.observability import configure_logging

ACME = TenantId("acme")
OTRO = TenantId("otro")
SID = "0123456789abcdef0123456789abcdef"
SIGNER = "firma@example.invalid"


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
    assert set(stored) == {
        "state",
        "created_at",
        "external_ref",
        "version",
        "subject_ref",
        "aggregate",
        "expiry_due_at",
    }
    assert stored["subject_ref"] == "sujeto-1"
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


def test_purge_removes_the_subject_field(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = replace(_session(), state=SessionState.EXPIRED)
    repo.save(session)
    path = f"tenants/acme/sessions/{session.session_id.value}"
    assert db.docs[path]["subject_ref"] == "sujeto-1"
    repo.save(session.purge(), expected_version=session.version)
    assert db.docs[path]["subject_ref"] is None
    assert repo.list_by_subject(ACME, SubjectRef("sujeto-1")) == ()


def test_list_by_subject_checks_the_subject_inside_the_aggregate(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session()
    repo.save(session)
    db.docs[f"tenants/acme/sessions/{session.session_id.value}"]["subject_ref"] = "sujeto-2"
    assert repo.list_by_subject(ACME, SubjectRef("sujeto-2")) == ()


def test_list_by_subject_rejects_a_document_of_another_tenant(
    repo: FirestoreSessionRepository, db: _FakeFirestore
) -> None:
    session = _session(OTRO)
    repo.save(session)
    sid = session.session_id.value
    db.docs[f"tenants/acme/sessions/{sid}"] = db.docs[f"tenants/otro/sessions/{sid}"]
    with pytest.raises(TenantIsolationError):
        repo.list_by_subject(ACME, SubjectRef("sujeto-1"))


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


def test_there_is_one_client_per_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """Alternar la base de operación y la de plataforma no crea un cliente en cada llamada."""
    created: list[str] = []

    class _Module:
        def Client(self, *, project: str, database: str) -> object:  # noqa: N802 - SDK
            created.append(database)
            return object()

    monkeypatch.setattr(_client, "require", lambda module, package: _Module())
    _client.firestore_client.cache_clear()
    try:
        for index in range(10):
            _client.firestore_client("proj", ("og-db", "og-plataforma")[index % 2])
    finally:
        _client.firestore_client.cache_clear()
    assert created == ["og-db", "og-plataforma"]


def test_every_store_uses_the_configured_database(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    fake = _FakeFirestore()

    def client(project: str, database: str = "(default)") -> _FakeFirestore:
        calls.append((project, database))
        return fake

    monkeypatch.setattr(persistence, "firestore_client", client)
    settings = Settings(
        gcp_project="proj",
        firestore_database="og-db",
        firestore_platform_database="og-plataforma",
    )
    FirestoreSessionRepository(settings).find(ACME, SessionId(SID))
    FirestoreSessionRepository(settings).list_by_subject(ACME, SubjectRef("sujeto-1"))
    persistence.FirestoreCapabilityRegistry(settings).tenant_capabilities(ACME)
    persistence.FirestoreMutexLock(settings).is_held(ACME, "r")
    persistence.FirestoreIdempotencyStore(settings).result_for(ACME, "s", "k")
    persistence.FirestoreFlowSpecRepository(settings).get_version("acme:flujo", "1.0.0")
    # Sesiones, mutex e idempotencia van a la base de operación; catálogo y specs, a la de
    # plataforma.
    assert calls == [
        ("proj", "og-db"),
        ("proj", "og-db"),
        ("proj", "og-plataforma"),
        ("proj", "og-db"),
        ("proj", "og-db"),
        ("proj", "og-plataforma"),
    ]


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
    monkeypatch.setattr(persistence, "signing_access_token", lambda: "token-de-prueba")
    settings = Settings(artifact_bucket="b", signer_service_account=SIGNER)
    return GcsObjectStorage(settings), bucket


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
    for prefix in ("../otro/", "s1/../../otro/", "s1/./", "s1\\..\\otro"):
        with pytest.raises(TenantIsolationError):
            store.delete_prefix(ACME, prefix)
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


# ----------------------------------------------------------------------------
# Dos depósitos
# ----------------------------------------------------------------------------


class _ObjectBlob:
    def __init__(self, bucket: _ObjectBucket, name: str) -> None:
        self.bucket = bucket
        self.name = name
        self.metadata: dict[str, str] = {}
        self.custom_time: Any = None
        self.generation = 0
        self.size = 0

    def upload_from_string(self, data: bytes, *, content_type: str) -> None:
        self.bucket.gcs.generation += 1
        self.bucket.objects[(self.name, self.bucket.gcs.generation)] = data

    def _live(self) -> bytes | None:
        generations = [g for n, g in self.bucket.objects if n == self.name]
        return self.bucket.objects[(self.name, max(generations))] if generations else None

    def download_as_bytes(self, *, raw_download: bool = False) -> bytes:
        data = self._live()
        if data is None:
            raise NotFound(self.name)
        return data

    def generate_signed_url(self, **kwargs: Any) -> str:
        self.bucket.gcs.signed.append((self.bucket.name, self.name, kwargs))
        return "https://example.invalid/u"


def test_an_object_is_downloaded_without_decompressing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Un `Content-Encoding: gzip` no puede expandirse más allá del tamaño comprobado."""
    gcs, asked = _Gcs(), []
    monkeypatch.setattr(persistence, "storage_client", lambda project: gcs)
    download = _ObjectBlob.download_as_bytes

    def _spy(self: _ObjectBlob, **kwargs: Any) -> bytes:
        asked.append(kwargs)
        return download(self, **kwargs)

    monkeypatch.setattr(_ObjectBlob, "download_as_bytes", _spy)
    storage = persistence.GcsObjectStorage(Settings(artifact_bucket="a"))
    ref = storage.put(persistence.TenantId("acme"), "sessions/s/DOC_FRONT", b"datos")
    assert storage.get(persistence.TenantId("acme"), ref) == b"datos"
    assert asked == [{"raw_download": True}]


class _ObjectBucket:
    def __init__(self, gcs: _Gcs, name: str) -> None:
        self.gcs = gcs
        self.name = name
        self.objects: dict[tuple[str, int], bytes] = {}
        #: Generaciones cuyo borrado falla (p. ej. permiso denegado).
        self.denied: set[tuple[str, int]] = set()

    def blob(self, name: str) -> _ObjectBlob:
        return _ObjectBlob(self, name)

    def get_blob(self, name: str) -> _ObjectBlob | None:
        blob = self.blob(name)
        data = blob._live()
        if data is None:
            return None
        blob.size = len(data)
        return blob

    def list_blobs(self, prefix: str, versions: bool) -> list[_ObjectBlob]:
        assert versions, "el borrado debe ver todas las generaciones"
        found = []
        for (name, generation), data in sorted(self.objects.items()):
            if name.startswith(prefix):
                blob = self.blob(name)
                blob.generation, blob.size = generation, len(data)
                found.append(blob)
        return found

    def delete_blob(self, name: str, generation: int) -> None:
        if (name, generation) in self.denied:
            raise PermissionError(name)
        if self.objects.pop((name, generation), None) is None:
            raise NotFound(name)


class _Gcs:
    def __init__(self) -> None:
        self.generation = 0
        self.buckets: dict[str, _ObjectBucket] = {}
        self.signed: list[tuple[str, str, dict[str, Any]]] = []

    def bucket(self, name: str) -> _ObjectBucket:
        return self.buckets.setdefault(name, _ObjectBucket(self, name))

    def names(self, bucket: str) -> list[str]:
        return sorted(name for name, _ in self.bucket(bucket).objects)


@pytest.fixture()
def gcs(monkeypatch: pytest.MonkeyPatch) -> _Gcs:
    fake = _Gcs()
    monkeypatch.setattr(persistence, "storage_client", lambda project: fake)
    monkeypatch.setattr(persistence, "signing_access_token", lambda: "token-de-prueba")
    return fake


def _store(**settings: Any) -> GcsObjectStorage:
    values = {"signer_service_account": SIGNER, **settings}
    return GcsObjectStorage(Settings(artifact_bucket="docs", biometrics_bucket="bio", **values))


@pytest.mark.parametrize(
    ("slot", "bucket"),
    [
        ("SELFIE", "bio"),
        ("SELFIE-0123456789abcdef", "bio"),
        ("LIVENESS_VIDEO", "bio"),
        ("LIVENESS_REFERENCE-2", "bio"),
        ("DOC_FRONT", "docs"),
        ("DOC_BACK-0123456789abcdef", "docs"),
    ],
)
def test_every_operation_uses_the_bucket_of_the_slot(gcs: _Gcs, slot: str, bucket: str) -> None:
    store = _store()
    key = f"sessions/s1/{slot}"
    ref = store.put(ACME, key, b"foto")
    assert ref.bucket == bucket and gcs.names(bucket) == [f"tenants/acme/{key}"]
    assert store.get(ACME, ref) == b"foto" and store.exists(ACME, ref)
    store.seal_upload(ACME, key)
    assert list(gcs.bucket(bucket).objects.values()) == [b""]
    assert not store.exists(ACME, ref)
    other = "docs" if bucket == "bio" else "bio"
    assert gcs.names(other) == []


def test_delete_prefix_walks_both_buckets(gcs: _Gcs) -> None:
    store = _store()
    for key in ("sessions/s1/SELFIE", "sessions/s1/DOC_FRONT", "sessions/s2/SELFIE"):
        store.put(ACME, key, b"x")
    store.put(OTRO, "sessions/s1/SELFIE", b"x")
    assert store.delete_prefix(ACME, "sessions/s1/") == 2
    assert gcs.names("docs") == []
    assert gcs.names("bio") == [
        "tenants/acme/sessions/s2/SELFIE",
        "tenants/otro/sessions/s1/SELFIE",
    ]


def test_delete_prefix_treats_the_prefix_as_a_directory(gcs: _Gcs) -> None:
    store = _store()
    for key in ("a/b/SELFIE", "a/b/DOC_FRONT", "a/bc/SELFIE", "a/bc/DOC_FRONT"):
        store.put(ACME, key, b"x")
    assert store.delete_prefix(ACME, "a/b") == 2
    assert gcs.names("docs") == ["tenants/acme/a/bc/DOC_FRONT"]
    assert gcs.names("bio") == ["tenants/acme/a/bc/SELFIE"]


def test_delete_prefix_raises_instead_of_returning_a_partial_count(gcs: _Gcs) -> None:
    store = _store()
    store.put(ACME, "sessions/s1/SELFIE", b"x")
    store.put(ACME, "sessions/s1/DOC_FRONT", b"x")
    gcs.bucket("docs").denied.update(gcs.bucket("docs").objects)
    with pytest.raises(OnboardingError):
        store.delete_prefix(ACME, "sessions/s1/")
    assert gcs.names("bio") == []  # lo demás se intenta igual


def test_get_of_a_missing_object(gcs: _Gcs) -> None:
    store = _store()
    ref = ObjectRef.build(
        scheme="gs", bucket="docs", key="tenants/acme/s1/doc", sha256="c" * 64, size_bytes=1
    )
    with pytest.raises(ObjectNotFoundError):
        store.get(ACME, ref)
    assert not store.exists(ACME, ref)


@pytest.mark.parametrize("key", ["tenants/otro/s1/doc", "tenants/acme/../otro/doc"])
def test_references_outside_the_tenant_are_refused(gcs: _Gcs, key: str) -> None:
    store = _store()
    ref = ObjectRef.build(scheme="gs", bucket="docs", key=key, sha256="c" * 64, size_bytes=1)
    gcs.bucket("docs").objects[(key, 1)] = b"x"
    with pytest.raises(TenantIsolationError):
        store.get(ACME, ref)
    with pytest.raises(TenantIsolationError):
        store.presign_get(ACME, ref)
    assert not store.exists(ACME, ref)
    assert store.delete_many(ACME, [ref]) == 0
    assert gcs.names("docs") == [key] and gcs.signed == []


def test_writes_refuse_dot_segments(gcs: _Gcs) -> None:
    store = _store()
    with pytest.raises(TenantIsolationError):
        store.put(ACME, "../../otro/1", b"x")
    with pytest.raises(TenantIsolationError):
        store.presign_put(ACME, "s1/../../otro/1")
    with pytest.raises(TenantIsolationError):
        store.seal_upload(ACME, "../otro/1")
    assert gcs.buckets == {}


def test_delete_many_removes_every_generation_of_exactly_the_requested_keys(gcs: _Gcs) -> None:
    store = _store()
    first = store.put(ACME, "sessions/s1/SELFIE", b"uno")
    store.put(ACME, "sessions/s1/SELFIE", b"dos")
    store.put(ACME, "sessions/s1/SELFIE-0123456789abcdef", b"vecino")
    doc = store.put(ACME, "sessions/s1/DOC_FRONT", b"a")
    store.put(ACME, "sessions/s1/DOC_FRONT", b"b")

    assert store.delete_many(ACME, [first, first, doc]) == 2

    assert gcs.names("bio") == ["tenants/acme/sessions/s1/SELFIE-0123456789abcdef"]
    assert gcs.names("docs") == []


def test_delete_many_does_not_take_a_longer_name_with_the_same_prefix(gcs: _Gcs) -> None:
    store = _store()
    short = store.put(ACME, "a/b", b"x")
    store.put(ACME, "a/bc", b"y")
    assert store.delete_many(ACME, [short]) == 1
    assert gcs.names("docs") == ["tenants/acme/a/bc"]


def test_delete_many_counts_only_keys_without_errors(gcs: _Gcs) -> None:
    store = _store()
    broken = store.put(ACME, "a/uno", b"x")
    fine = store.put(ACME, "a/dos", b"y")
    bucket = gcs.bucket("docs")
    bucket.denied.update(k for k in bucket.objects if k[0] == broken.key)
    assert store.delete_many(ACME, [broken, fine]) == 1
    assert gcs.names("docs") == [broken.key]


def test_a_denied_delete_while_handling_a_not_found_is_not_counted_as_deleted(gcs: _Gcs) -> None:
    store = _store()
    ref = store.put(ACME, "a/uno", b"x")
    gcs.bucket("docs").denied.update(gcs.bucket("docs").objects)
    try:
        raise NotFound("otro objeto")
    except NotFound:
        assert store.delete_many(ACME, [ref]) == 0
    assert gcs.names("docs") == [ref.key]


def test_a_timeout_while_handling_already_exists_is_not_a_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Reference:
        def create(self, data: dict[str, Any]) -> None:
            raise TimeoutError("sin respuesta")

    store = persistence.FirestoreIdempotencyStore(Settings())
    monkeypatch.setattr(type(store), "_document", lambda *a: _Reference())
    try:
        raise AlreadyExists("otra clave")
    except AlreadyExists:
        with pytest.raises(TimeoutError):
            store.reserve(ACME, "session", "k1")


def test_seal_reports_a_generation_it_could_not_delete(gcs: _Gcs) -> None:
    store = _store()
    store.put(ACME, "a/uno", b"x")
    gcs.bucket("docs").denied.update(gcs.bucket("docs").objects)
    with pytest.raises(OnboardingError):
        store.seal_upload(ACME, "a/uno")


def test_deleting_a_slot_takes_every_generation_from_both_buckets(gcs: _Gcs) -> None:
    store, sid = _store(), "1" * 32
    store.put(ACME, f"sessions/{sid}/SELFIE", b"uno")
    store.put(ACME, f"sessions/{sid}/SELFIE", b"dos")
    store.put(ACME, f"sessions/{sid}/SELFIE-1a2b", b"tres")
    store.put(ACME, f"sessions/{sid}/DOC_FRONT", b"foto")
    # Un objeto de la ranura que hubiera quedado en el otro depósito también se borra.
    gcs.bucket("docs").blob(f"tenants/acme/sessions/{sid}/SELFIE-viejo").upload_from_string(
        b"x", content_type="image/jpeg"
    )

    deleted = store.delete_session_slot(ACME, SessionId(sid), ArtifactSlot.SELFIE)

    assert deleted == 4
    assert gcs.names("bio") == []
    assert gcs.names("docs") == [f"tenants/acme/sessions/{sid}/DOC_FRONT"]


def test_a_slot_with_an_object_that_cannot_be_deleted_is_an_error(gcs: _Gcs) -> None:
    store, sid = _store(), "1" * 32
    store.put(ACME, f"sessions/{sid}/SELFIE", b"uno")
    gcs.bucket("bio").denied.update(gcs.bucket("bio").objects)

    with pytest.raises(OnboardingError):
        store.delete_session_slot(ACME, SessionId(sid), ArtifactSlot.SELFIE)


def test_signed_urls_use_the_configured_signer_without_a_local_key(gcs: _Gcs) -> None:
    store = _store()
    upload = store.presign_put(ACME, "sessions/s1/SELFIE", content_type="image/jpeg")
    ref = store.put(ACME, "sessions/s1/DOC_FRONT", b"x")
    store.presign_get(ACME, ref)
    assert upload.required_headers["x-goog-if-generation-match"] == "0"
    assert [(bucket, kw["method"]) for bucket, _, kw in gcs.signed] == [
        ("bio", "PUT"),
        ("docs", "GET"),
    ]
    for _, _, kwargs in gcs.signed:
        assert kwargs["service_account_email"] == SIGNER
        assert kwargs["access_token"] == "token-de-prueba"
        assert kwargs["version"] == "v4"


def test_the_upload_url_signs_the_size_limit(gcs: _Gcs) -> None:
    store = _store()
    upload = store.presign_put(ACME, "sessions/s1/SELFIE", max_bytes=1024)
    assert upload.required_headers["x-goog-content-length-range"] == "0,1024"
    signed = gcs.signed[-1][2]["headers"]
    assert signed == {"x-goog-if-generation-match": "0", "x-goog-content-length-range": "0,1024"}
    unlimited = store.presign_put(ACME, "sessions/s1/DOC_FRONT")
    assert "x-goog-content-length-range" not in unlimited.required_headers


def test_signing_without_a_signer_fails(gcs: _Gcs) -> None:
    store = _store()
    ref = store.put(ACME, "sessions/s1/DOC_FRONT", b"x")
    unsigned = _store(signer_service_account="")
    with pytest.raises(ConfigurationError):
        unsigned.presign_put(ACME, "sessions/s1/DOC_BACK")
    with pytest.raises(ConfigurationError):
        unsigned.presign_get(ACME, ref)
    assert gcs.signed == []


@pytest.mark.parametrize(("valid", "refreshes"), [(False, 1), (True, 0)])
def test_the_access_token_is_refreshed_only_when_needed(
    monkeypatch: pytest.MonkeyPatch, valid: bool, refreshes: int
) -> None:
    calls: list[Any] = []
    credentials = SimpleNamespace(valid=valid, token="vigente", refresh=calls.append)
    monkeypatch.setattr(_client, "_default_credentials", lambda: credentials)
    monkeypatch.setattr(_client, "require", lambda *a: SimpleNamespace(Request=object))
    assert _client.signing_access_token() == "vigente"
    assert len(calls) == refreshes


@pytest.mark.parametrize("operation", ["exists", "delete_many"])
def test_a_foreign_reference_is_discarded_and_signalled_once(gcs: _Gcs, operation: str) -> None:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    refs = [
        ObjectRef.build(scheme="gs", bucket="docs", key=key, sha256="c" * 64, size_bytes=1)
        for key in ("tenants/otro/s1/uno", "tenants/otro/s1/dos")
    ]
    try:
        if operation == "exists":
            assert _store().exists(ACME, refs[0]) is False
        else:
            assert _store().delete_many(ACME, refs) == 0
    finally:
        configure_logging(level="CRITICAL")

    (record,) = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert record["fields"]["event"] == "tenant_scope_mismatch"
    assert record["tenant_id"] == ACME.value and "otro" not in stream.getvalue()


def test_the_expiry_field_is_present_only_while_the_session_can_expire(
    db: _FakeFirestore, repo: FirestoreSessionRepository
) -> None:
    session = _session()
    path = f"tenants/acme/sessions/{session.session_id.value}"
    for state in sorted(SessionState):
        repo.save(replace(session, state=state))
        if state in EXPIRABLE_STATES:
            assert db.docs[path]["expiry_due_at"] == session.expires_at, state
        else:
            # Omitido, no nulo: un nulo entraría en la consulta por fecha del servicio.
            assert "expiry_due_at" not in db.docs[path], state
        repo.save(replace(session, state=SessionState.AWAITING_SUBJECT))
        assert db.docs[path]["expiry_due_at"] == session.expires_at
    repo.save(replace(session, expires_at=None))
    assert "expiry_due_at" not in db.docs[path]
