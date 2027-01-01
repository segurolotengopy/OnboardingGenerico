"""Conformidad de contrato de los adaptadores.

Tres cosas se verifican aquí y no en las pruebas unitarias:

1. **Cobertura**: existe un adaptador en memoria para *cada* puerto declarado.
   Un puerto sin doble de prueba es un puerto que nadie ejercita.
2. **Firma**: cada implementación respeta el nombre y los parámetros del
   método abstracto. Un adaptador que renombra un parámetro compila y falla
   en producción.
3. **Arquitectura**: importar el paquete no arrastra SDKs de nube, el núcleo
   no importa adaptadores, y los puertos no exponen primitivas de DynamoDB.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
# La tabla de DynamoDB hecha a mano vive con las pruebas unitarias.
_UNIT = Path(__file__).resolve().parents[1] / "unit"
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from gcp_firestore_fake import FakeFirestore  # noqa: E402
from gcp_firestore_review_fake import install as install_firestore_review  # noqa: E402
from test_aws_capability_registry import _Resource as _RegistryResource  # noqa: E402
from test_aws_session_repository import _LockTable  # noqa: E402
from test_aws_storage_delete_prefix import BIO, DOCS, KMS_ARN, _FakeS3  # noqa: E402
from test_aws_tenant_state import _ClientError, _Resource, _Table  # noqa: E402
from test_gcp_persistence import _Gcs  # noqa: E402

import onboarding_generico  # noqa: E402
from onboarding_generico.adapters import inmemory  # noqa: E402
from onboarding_generico.adapters.aws import human_review as dynamo_review  # noqa: E402
from onboarding_generico.adapters.aws import persistence as dynamo_persistence  # noqa: E402
from onboarding_generico.adapters.aws import tenant_config as dynamo_config  # noqa: E402
from onboarding_generico.adapters.gcp import human_review as gcp_review  # noqa: E402
from onboarding_generico.adapters.gcp import persistence as gcp_persistence  # noqa: E402
from onboarding_generico.adapters.gcp import tenant_config as gcp_config  # noqa: E402
from onboarding_generico.adapters.inmemory.provisioning import (  # noqa: E402
    InMemoryProvisioningRepository,
)
from onboarding_generico.config import Settings, load_settings  # noqa: E402
from onboarding_generico.crypto.envelope import (  # noqa: E402
    EnvelopeCipher,
    EnvelopeFieldCipher,
    LocalKeyProvider,
    SystemRandom,
)
from onboarding_generico.crypto.material_cache import AtomicMaterialCache  # noqa: E402
from onboarding_generico.domain.enums import (  # noqa: E402
    ArtifactSlot,
    Capability,
    DecisionOutcome,
    DocumentType,
    EvidenceKind,
    ReviewField,
    SessionState,
)
from onboarding_generico.domain.session import (  # noqa: E402
    EXPIRABLE_STATES,
    PURGED_SUBJECT,
    OnboardingSession,
)
from onboarding_generico.domain.value_objects import (  # noqa: E402
    FlowSpecRef,
    ObjectRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from onboarding_generico.errors import DomainError, ValidationError  # noqa: E402
from onboarding_generico.ports import ALL_PORTS  # noqa: E402
from onboarding_generico.ports.human_review import HumanReviewPort, ReviewReason  # noqa: E402
from onboarding_generico.ports.object_storage import ObjectStorage  # noqa: E402
from onboarding_generico.ports.repository import (  # noqa: E402
    CapabilityRegistryRepository,
    ExpiryPosition,
    IdempotencyStore,
    MutexLock,
    SessionPosition,
    SessionRepository,
)

_KEYS = LocalKeyProvider(b"clave-raiz-de-prueba-32-bytes-xx")


def _instances() -> list[Any]:
    """Una instancia de cada adaptador en memoria, más los de criptografía."""
    return [
        inmemory.InMemoryAuthorizationProvider(),
        inmemory.InMemoryCapabilityRegistry(),
        inmemory.InMemoryConfigProvider(),
        inmemory.InMemoryDocumentAlignment(),
        inmemory.InMemoryEventBus(),
        inmemory.InMemoryFaceMatch(),
        inmemory.InMemoryFlowSpecRepository(),
        inmemory.InMemoryForgeryDetection(),
        inmemory.InMemoryHumanReview(),
        inmemory.InMemoryIdempotencyStore(),
        inmemory.InMemoryLiveness(),
        inmemory.InMemoryLlm(),
        inmemory.InMemoryMrzReader(),
        inmemory.InMemoryMutexLock(),
        inmemory.InMemoryObjectStorage(),
        inmemory.InMemoryOcrProvider(),
        InMemoryProvisioningRepository(),
        inmemory.InMemorySaga(),
        inmemory.InMemorySecretsProvider(),
        inmemory.InMemorySessionRepository(),
        inmemory.InMemoryTelemetry(),
        _KEYS,
        EnvelopeFieldCipher(EnvelopeCipher(_KEYS), _KEYS),
        AtomicMaterialCache(),
        SystemRandom(),
    ]


ADAPTERS = _instances()


# --------------------------------------------------------------------------
# Cobertura de puertos
# --------------------------------------------------------------------------


@pytest.mark.parametrize("port", ALL_PORTS, ids=lambda p: p.__name__)
def test_every_port_has_an_in_memory_adapter(port: type) -> None:
    matches = [a for a in ADAPTERS if isinstance(a, port)]
    assert matches, f"no hay adaptador en memoria para {port.__name__}"


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda a: type(a).__name__)
def test_no_abstract_method_is_left_unimplemented(adapter: Any) -> None:
    """Instanciar ya lo garantiza en Python, pero se comprueba explícitamente."""
    pending = getattr(type(adapter), "__abstractmethods__", frozenset())
    assert pending == frozenset(), f"{type(adapter).__name__} deja métodos sin implementar"


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda a: type(a).__name__)
def test_signatures_match_the_port(adapter: Any) -> None:
    """Renombrar un parámetro rompe a los llamadores por palabra clave."""
    for port in ALL_PORTS:
        if not isinstance(adapter, port):
            continue
        for name in getattr(port, "__abstractmethods__", frozenset()):
            port_signature = inspect.signature(getattr(port, name))
            adapter_signature = inspect.signature(getattr(type(adapter), name))
            port_params = [p for p in port_signature.parameters.values() if p.name != "self"]
            adapter_params = [p for p in adapter_signature.parameters.values() if p.name != "self"]
            assert len(port_params) == len(adapter_params), (
                f"{type(adapter).__name__}.{name} cambia el número de parámetros de "
                f"{port.__name__}.{name}"
            )
            for expected, actual in zip(port_params, adapter_params, strict=True):
                assert expected.kind == actual.kind, (
                    f"{type(adapter).__name__}.{name}: el parámetro '{actual.name}' cambia de "
                    f"clase respecto a {port.__name__}"
                )
                if expected.kind is inspect.Parameter.KEYWORD_ONLY:
                    assert expected.name == actual.name, (
                        f"{type(adapter).__name__}.{name}: el parámetro por palabra clave "
                        f"'{expected.name}' fue renombrado a '{actual.name}'"
                    )
                    assert expected.default == actual.default, (
                        f"{type(adapter).__name__}.{name}: el valor por defecto de "
                        f"'{expected.name}' no coincide con el del puerto"
                    )


# --------------------------------------------------------------------------
# Comportamiento común exigido por los contratos
# --------------------------------------------------------------------------


def test_session_repository_contract(tenant: TenantId) -> None:
    from onboarding_generico.errors import SessionNotFoundError

    repository = inmemory.InMemorySessionRepository()
    missing = SessionId.generate()
    assert repository.find(tenant, missing) is None
    with pytest.raises(SessionNotFoundError):
        repository.get(tenant, missing)


@pytest.fixture(params=["memoria", "dynamodb", "firestore"])
def subject_sessions(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> SessionRepository:
    if request.param == "memoria":
        return inmemory.InMemorySessionRepository()
    if request.param == "firestore":
        _firestore(monkeypatch)
        return gcp_persistence.FirestoreSessionRepository(Settings())
    from test_aws_session_repository import _FakeResource, _FakeTable

    class _UnorderedSubjectIndex(_FakeTable):
        """Entrega GSI4 desordenado: el orden del puerto no puede depender del índice."""

        def query(self, **kw: Any) -> dict[str, Any]:
            response = super().query(**kw)
            if kw.get("IndexName") == "GSI4":
                response["Items"].sort(key=lambda item: item["SK"])
            return response

    table = _UnorderedSubjectIndex()
    monkeypatch.setattr(dynamo_persistence, "resource", lambda *a: _FakeResource(table))
    return dynamo_persistence.DynamoDbSessionRepository(Settings())


def test_list_by_subject_contract(subject_sessions: SessionRepository) -> None:
    subject = SubjectRef("titular-1")
    start = datetime(2026, 1, 1, tzinfo=UTC)

    def _save(
        number: int, tenant_id: TenantId = _ACME, age: int | None = None, **changes: Any
    ) -> OnboardingSession:
        session = OnboardingSession(
            session_id=SessionId(f"{number:032x}"),
            tenant_id=tenant_id,
            subject=subject,
            country="MX",
            document_type=DocumentType.INE_2019,
            tier="standard",
            spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
            version=1,
            created_at=start + timedelta(minutes=number if age is None else age),
        )
        return subject_sessions.save(replace(session, **changes))

    # Más que una página habitual. La antigüedad no sigue ni al orden de guardado ni al del
    # identificador: solo ordenar por fecha da el resultado esperado.
    saved = [_save((i * 37) % 120 + 1, age=(i * 53) % 120) for i in range(120)]
    expected = sorted(saved, key=lambda s: s.created_at)
    _save(500, _OTHER)
    _save(501, subject=SubjectRef("titular-2"))
    _save(502, state=SessionState.PURGED)
    _save(503, state=SessionState.PURGED, subject=SubjectRef(PURGED_SUBJECT))

    assert subject_sessions.list_by_subject(_ACME, subject) == tuple(expected)
    assert subject_sessions.list_by_subject(_ACME, SubjectRef("nadie")) == ()
    assert subject_sessions.list_by_subject(_ACME, SubjectRef(PURGED_SUBJECT)) == ()


def _listed(number: int, minute: int, tenant_id: TenantId | None = None) -> OnboardingSession:
    return OnboardingSession(
        session_id=SessionId(f"{number:032x}"),
        tenant_id=tenant_id or _ACME,
        subject=SubjectRef("titular-1"),
        country="MX",
        document_type=DocumentType.INE_2019,
        tier="standard",
        spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
        state=SessionState.EXPIRED,
        version=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=minute),
    )


def _position(session: OnboardingSession) -> SessionPosition:
    return SessionPosition(session.created_at, session.session_id)


def test_list_by_state_cursor_contract(subject_sessions: SessionRepository) -> None:
    # Varias con la misma fecha: el identificador desempata.
    saved = [_listed((n * 7) % 11 + 1, minute=(n * 7) % 11 % 3) for n in range(11)]
    for session in (*saved, _listed(100, 1, _OTHER)):
        subject_sessions.save(session)
    expected = sorted(saved, key=lambda s: (s.created_at, s.session_id.value))
    state = SessionState.EXPIRED

    walked: list[OnboardingSession] = []
    after = None
    while True:
        page = subject_sessions.list_by_state(_ACME, state, limit=2, after=after)
        walked.extend(page)
        if len(page) < 2:
            break
        after = _position(page[-1])
    assert walked == expected

    cutoff = datetime(2026, 1, 1, 0, 2, tzinfo=UTC)
    older = [s for s in expected if s.created_at < cutoff]
    bounded = subject_sessions.list_by_state(
        _ACME, state, older_than=cutoff, after=_position(expected[1])
    )
    assert list(bounded) == older[2:]
    for late in (older[-1], expected[-1]):
        assert (
            subject_sessions.list_by_state(
                _ACME, state, older_than=late.created_at, after=_position(late)
            )
            == ()
        )
    later = SessionPosition(cutoff + timedelta(minutes=5), SessionId("0" * 32))
    assert subject_sessions.list_by_state(_ACME, state, older_than=cutoff, after=later) == ()

    # La sesión de la posición cambió de estado: el recorrido sigue desde el mismo lugar.
    gone = expected[4]
    subject_sessions.save(replace(gone, state=SessionState.PURGED, version=2), expected_version=1)
    rest = subject_sessions.list_by_state(_ACME, state, after=_position(gone))
    assert list(rest) == expected[5:]


def test_a_session_position_needs_a_timezone() -> None:
    with pytest.raises(ValidationError):
        SessionPosition(datetime(2026, 1, 1), SessionId("0" * 32))


_NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def _due(
    number: int,
    seconds: int,
    tenant_id: TenantId | None = None,
    state: SessionState = SessionState.CREATED,
) -> OnboardingSession:
    """Alta que vence `seconds` después de `_NOW` (negativo: ya venció)."""
    return replace(
        _listed(number, 0, tenant_id), state=state, expires_at=_NOW + timedelta(seconds=seconds)
    )


def _due_position(session: OnboardingSession) -> ExpiryPosition:
    assert session.expires_at is not None
    return ExpiryPosition(session.expires_at, session.session_id)


def test_list_overdue_contract(subject_sessions: SessionRepository) -> None:
    # La fecha no sigue al identificador y hay empates que el identificador desempata.
    overdue = [
        _due(
            (n * 7) % 11 + 1,
            -60 * (n % 3),
            state=sorted(EXPIRABLE_STATES)[n % 3],
        )
        for n in range(11)
    ]
    live = [_due(20, 1), _due(21, 3600)]
    unbounded = replace(_due(22, 0), expires_at=None)
    closed = [
        _due(30 + n, -3600, state=state)
        for n, state in enumerate(sorted(set(SessionState) - EXPIRABLE_STATES))
    ]
    for session in (*overdue, *live, unbounded, *closed):
        subject_sessions.save(session)
    expected = sorted((_due_position(s) for s in overdue), key=lambda position: position.order_key)

    def _page(**kwargs: Any) -> tuple[ExpiryPosition, ...]:
        return subject_sessions.list_overdue(_ACME, now=_NOW, **kwargs)

    assert list(_page()) == expected  # incluye las que vencen exactamente en `now`
    assert expected[-1].expires_at == _NOW
    walked: list[ExpiryPosition] = []
    after = None
    while True:
        page = _page(limit=2, after=after)
        walked.extend(page)
        if len(page) < 2:
            break
        after = page[-1]
    assert walked == expected
    assert _page(limit=0) == () and _page(limit=-1) == ()

    just_before = subject_sessions.list_overdue(_ACME, now=_NOW - timedelta(microseconds=1))
    assert list(just_before) == [p for p in expected if p.expires_at < _NOW]

    later = ExpiryPosition(_NOW + timedelta(seconds=1), SessionId("0" * 32))
    assert _page(after=later) == ()

    # La sesión de la posición ya no está en el listado: se sigue desde el mismo lugar.
    gone = next(s for s in overdue if s.session_id == expected[4].session_id)
    subject_sessions.save(
        replace(gone, state=SessionState.CANCELLED, version=2), expected_version=1
    )
    assert list(_page(after=expected[4])) == expected[5:]


def test_list_overdue_never_crosses_tenants(subject_sessions: SessionRepository) -> None:
    mine = [_due(number, -60) for number in (1, 3)]
    theirs = [_due(number, -60, _OTHER) for number in (2, 4)]
    for session in (*mine, *theirs):
        subject_sessions.save(session)

    for tenant_id, own, foreign in ((_ACME, mine, theirs), (_OTHER, theirs, mine)):
        listed = subject_sessions.list_overdue(tenant_id, now=_NOW)
        assert list(listed) == [_due_position(s) for s in own]
        for session in foreign:
            after = _due_position(session)
            assert list(subject_sessions.list_overdue(tenant_id, now=_NOW, after=after)) == [
                _due_position(s) for s in own if s.session_id.value > session.session_id.value
            ]


def test_expiry_dates_need_a_timezone(subject_sessions: SessionRepository) -> None:
    with pytest.raises(ValidationError):
        ExpiryPosition(datetime(2026, 1, 1), SessionId("0" * 32))
    for limit in (0, 10):
        with pytest.raises(ValidationError):
            subject_sessions.list_overdue(_ACME, now=datetime(2026, 1, 1), limit=limit)


def test_stalled_expiry_survives_the_repository(subject_sessions: SessionRepository) -> None:
    now = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
    session = OnboardingSession(
        session_id=SessionId(f"{1:032x}"),
        tenant_id=_ACME,
        subject=SubjectRef("titular-1"),
        country="MX",
        document_type=DocumentType.INE_2019,
        tier="standard",
        spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
        state=SessionState.PENDING_REVIEW,
        version=1,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    subject_sessions.save(session)
    subject_sessions.save(session.expire_stalled(now), expected_version=1)

    stored = subject_sessions.get(_ACME, session.session_id)
    assert stored.state is SessionState.EXPIRED and stored.stalled_at == now
    listed = subject_sessions.list_by_state(_ACME, SessionState.EXPIRED, older_than=now)
    assert [s.stalled_at for s in listed] == [now]

    subject_sessions.save(stored.purge(now=now), expected_version=stored.version)
    assert subject_sessions.get(_ACME, session.session_id).stalled_at is None


@pytest.fixture(params=["memoria", "gcs"])
def storage(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> ObjectStorage:
    if request.param == "memoria":
        return inmemory.InMemoryObjectStorage(bucket="og-test-artifacts")
    fake = _Gcs()
    monkeypatch.setattr(gcp_persistence, "storage_client", lambda project: fake)
    return gcp_persistence.GcsObjectStorage(Settings(artifact_bucket="og-test-artifacts"))


def _firestore(monkeypatch: pytest.MonkeyPatch) -> FakeFirestore:
    fake = FakeFirestore()
    monkeypatch.setattr(gcp_persistence, "firestore_client", lambda *a: fake)
    monkeypatch.setattr(
        gcp_persistence, "firestore_transactional", lambda fn: lambda tx: fake.run(fn, tx)
    )
    return fake


@pytest.fixture(params=["memoria", "firestore", "dynamodb"])
def lock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> MutexLock:
    if request.param == "memoria":
        return inmemory.InMemoryMutexLock()
    if request.param == "dynamodb":
        table = _LockTable()
        monkeypatch.setattr(dynamo_persistence, "resource", lambda service, region: table)
        return dynamo_persistence.DynamoDbMutexLock(Settings())
    _firestore(monkeypatch)
    return gcp_persistence.FirestoreMutexLock(Settings())


class _IdempotencyTable(_Table):
    """La tabla hecha a mano más `update_item`, con las dos condiciones literales del adaptador."""

    def update_item(self, **kw: Any) -> None:
        key = (kw["Key"]["PK"], kw["Key"]["SK"])
        current = self.items.get(key)
        values = kw["ExpressionAttributeValues"]
        condition = kw.get("ConditionExpression")
        assert kw["UpdateExpression"] == "SET #r = :r"
        assert kw["ExpressionAttributeNames"] == {"#r": "result"}
        # DynamoDB rechaza un valor declarado que ninguna expresión usa.
        assert set(values) == ({":r", ":expected"} if condition == "#r = :expected" else {":r"})
        if condition == "attribute_not_exists(#r)":
            failed = current is not None and "result" in current
        elif condition == "#r = :expected":
            failed = current is None or current.get("result") != values[":expected"]
        else:
            assert condition is None
            failed = False
        if failed:
            raise _ClientError("ConditionalCheckFailedException")
        base = current or {"PK": key[0], "SK": key[1]}
        self.items[key] = {**base, "result": dict(values[":r"])}


def _dynamo_idempotency(
    monkeypatch: pytest.MonkeyPatch, table: _IdempotencyTable
) -> IdempotencyStore:
    class _Single:
        def Table(self, name: str) -> _IdempotencyTable:  # noqa: N802 - nombre de la API de boto3
            return table

    monkeypatch.setattr(dynamo_persistence, "resource", lambda service, region: _Single())
    return dynamo_persistence.DynamoDbIdempotencyStore(Settings())


@pytest.fixture(params=["memoria", "dynamodb", "firestore"])
def idempotency(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> IdempotencyStore:
    if request.param == "memoria":
        return inmemory.InMemoryIdempotencyStore()
    if request.param == "dynamodb":
        return _dynamo_idempotency(monkeypatch, _IdempotencyTable())
    _firestore(monkeypatch)
    return gcp_persistence.FirestoreIdempotencyStore(Settings())


def test_object_storage_contract(
    storage: ObjectStorage, tenant: TenantId, other_tenant: TenantId
) -> None:
    from onboarding_generico.errors import (
        IntegrityError,
        ObjectNotFoundError,
        TenantIsolationError,
    )

    ref = storage.put(tenant, "docs/1", b"contenido", content_type="image/jpeg")

    # El adaptador prefija con el tenant: el llamador no puede escaparse.
    assert ref.key.startswith(f"tenants/{tenant.value}/")
    assert storage.get(tenant, ref) == b"contenido"
    assert storage.exists(tenant, ref) is True

    # I6: el sha256 declarado se verifica antes de devolver los bytes.
    corrupted = ObjectRef.build(
        scheme="mem", bucket=ref.bucket, key=ref.key, sha256="0" * 64, size_bytes=ref.size_bytes
    )
    with pytest.raises(IntegrityError):
        storage.get(tenant, corrupted)

    # Aislamiento: la referencia de otro tenant no se lee.
    with pytest.raises(TenantIsolationError):
        storage.get(other_tenant, ref)
    assert storage.exists(other_tenant, ref) is False

    # Salto de directorio rechazado.
    with pytest.raises(TenantIsolationError):
        storage.put(tenant, "../../otro/1", b"x")

    assert storage.delete_many(tenant, [ref]) == 1
    with pytest.raises(ObjectNotFoundError):
        storage.get(tenant, ref)


@pytest.fixture(params=["memoria", "s3", "gcs"])
def prefix_storage(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> ObjectStorage:
    if request.param == "memoria":
        return inmemory.InMemoryObjectStorage(bucket="og-test-artifacts")
    if request.param == "s3":
        s3 = _FakeS3()
        monkeypatch.setattr(dynamo_persistence, "client", lambda service, region: s3)
        return dynamo_persistence.S3ObjectStorage(
            Settings(artifact_bucket=DOCS, biometrics_bucket=BIO, storage_kms_key_arn=KMS_ARN)
        )
    fake = _Gcs()
    monkeypatch.setattr(gcp_persistence, "storage_client", lambda project: fake)
    return gcp_persistence.GcsObjectStorage(Settings(artifact_bucket="og-test-artifacts"))


def test_delete_prefix_treats_the_prefix_as_a_directory(
    prefix_storage: ObjectStorage, tenant: TenantId
) -> None:
    kept = prefix_storage.put(tenant, "a/bc/uno", b"x")
    removed = prefix_storage.put(tenant, "a/b/uno", b"x")

    assert prefix_storage.delete_prefix(tenant, "a/b") == 1

    assert prefix_storage.exists(tenant, removed) is False
    assert prefix_storage.exists(tenant, kept) is True


@pytest.fixture(params=["memoria", "s3", "gcs"])
def capped_storage(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Callable[[int], ObjectStorage]:
    """Los tres almacenes con el tope que pida la prueba, sobre los mismos objetos."""
    if request.param == "memoria":
        memory = inmemory.InMemoryObjectStorage(bucket="og-test-artifacts")

        def _memory(limit: int) -> ObjectStorage:
            memory._max_bytes = limit
            return memory

        return _memory
    if request.param == "s3":
        s3 = _FakeS3()
        monkeypatch.setattr(dynamo_persistence, "client", lambda service, region: s3)
        return lambda limit: dynamo_persistence.S3ObjectStorage(
            Settings(
                artifact_bucket=DOCS,
                biometrics_bucket=BIO,
                storage_kms_key_arn=KMS_ARN,
                max_artifact_bytes=limit,
            )
        )
    fake = _Gcs()
    monkeypatch.setattr(gcp_persistence, "storage_client", lambda project: fake)
    return lambda limit: gcp_persistence.GcsObjectStorage(
        Settings(artifact_bucket="og-test-artifacts", max_artifact_bytes=limit)
    )


def test_get_rejects_an_object_over_the_limit_before_computing_anything(
    capped_storage: Callable[[int], ObjectStorage], tenant: TenantId
) -> None:
    data = b"datos"  # el doble de S3 devuelve siempre este contenido
    ref = capped_storage(len(data)).put(tenant, "docs/1", data)
    assert capped_storage(len(data)).get(tenant, ref) == data
    # Con el hash mal declarado sigue siendo un rechazo por tamaño: no se llegó a compararlo.
    wrong = ObjectRef(uri=ref.uri, bucket=ref.bucket, key=ref.key, sha256="0" * 64)
    for candidate in (ref, wrong):
        with pytest.raises(ValidationError):
            capped_storage(len(data) - 1).get(tenant, candidate)


def test_object_storage_presign_roundtrip(tenant: TenantId) -> None:
    storage = inmemory.InMemoryObjectStorage()
    url = storage.presign_put(tenant, "docs/2", ttl_seconds=60, max_bytes=1024).url
    assert "token=" in url and "max_bytes=1024" in url
    assert storage.resolve_presigned(url) == f"tenants/{tenant.value}/docs/2"
    assert storage.resolve_presigned("mem://b/k?token=falso") is None


def test_mutex_lock_contract(lock: MutexLock, tenant: TenantId) -> None:
    from onboarding_generico.errors import LockAcquisitionError

    token = lock.acquire(tenant, "purge", ttl_seconds=60)
    assert lock.is_held(tenant, "purge") is True
    with pytest.raises(LockAcquisitionError):
        lock.acquire(tenant, "purge")
    # El token de vallado impide que un titular caducado libere el lock ajeno.
    assert lock.release(tenant, "purge", "fence-falso") is False
    assert lock.release(tenant, "purge", token) is True
    assert lock.is_held(tenant, "purge") is False


def test_two_acquisitions_never_share_a_token(
    lock: MutexLock, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("time.time", lambda: 1_000.0)
    first = lock.acquire(tenant, "purge", ttl_seconds=60)
    assert lock.release(tenant, "purge", first) is True
    second = lock.acquire(tenant, "purge", ttl_seconds=60)

    assert second != first
    assert lock.release(tenant, "purge", first) is False
    assert lock.release(tenant, "purge", second) is True


def test_mutex_lock_expires(tenant: TenantId) -> None:
    clock = {"now": 0.0}
    lock = inmemory.InMemoryMutexLock(clock=lambda: clock["now"])
    lock.acquire(tenant, "purge", ttl_seconds=10)
    clock["now"] = 11.0
    assert lock.is_held(tenant, "purge") is False
    assert lock.acquire(tenant, "purge")


def test_idempotency_store_contract(idempotency: IdempotencyStore, tenant: TenantId) -> None:
    store = idempotency
    assert store.reserve(tenant, "session", "k1") is True
    assert store.reserve(tenant, "session", "k1") is False
    assert store.result_for(tenant, "session", "k1") is None
    store.record_result(tenant, "session", "k1", {"session_id": "s1"})
    assert store.result_for(tenant, "session", "k1") == {"session_id": "s1"}
    # El alcance incluye el tenant.
    assert store.reserve(TenantId("globex"), "session", "k1") is True


def test_replace_result_contract(idempotency: IdempotencyStore, tenant: TenantId) -> None:
    store = idempotency
    first = {"status": "pending", "reason": None, "extra": "a"}
    second = {"status": "closing"}

    def replace(result: dict[str, Any], expected: dict[str, Any] | None) -> bool:
        return store.replace_result(
            tenant,
            "scope",
            "k",
            result,
            expected=expected,
        )

    assert replace(second, first) is False
    assert store.result_for(tenant, "scope", "k") is None
    assert replace(first, None) is True
    assert store.result_for(tenant, "scope", "k") == first
    assert replace(second, None) is False
    assert store.result_for(tenant, "scope", "k") == first
    # Los campos anteriores desaparecen.
    assert replace(second, first) is True
    assert store.result_for(tenant, "scope", "k") == second
    # Un esperado viejo no escribe nada.
    assert replace({"status": "pending"}, first) is False
    assert store.result_for(tenant, "scope", "k") == second


def test_replace_result_treats_a_reserved_key_as_empty_and_isolates_tenants(
    idempotency: IdempotencyStore, tenant: TenantId
) -> None:
    store = idempotency
    other = TenantId("globex")
    assert store.reserve(tenant, "scope", "k") is True
    assert store.replace_result(
        tenant,
        "scope",
        "k",
        {"n": "a"},
        expected=None,
    )
    assert store.replace_result(
        other,
        "scope",
        "k",
        {"n": "b"},
        expected=None,
    )
    assert store.result_for(tenant, "scope", "k") == {"n": "a"}
    assert store.result_for(other, "scope", "k") == {"n": "b"}


@pytest.mark.parametrize("cloud", ["dynamodb", "firestore"])
def test_replace_result_propagates_any_other_error(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId, cloud: str
) -> None:
    class _Throttled(_IdempotencyTable):
        def update_item(self, **kw: Any) -> None:
            raise _ClientError("ProvisionedThroughputExceededException")

    if cloud == "dynamodb":
        store = _dynamo_idempotency(monkeypatch, _Throttled())
    else:
        _firestore(monkeypatch).read_only = True
        store = gcp_persistence.FirestoreIdempotencyStore(Settings())

    with pytest.raises(Exception, match=r"Throughput|solo puede leer"):
        store.replace_result(
            tenant,
            "scope",
            "k",
            {"n": "a"},
            expected=None,
        )


def test_dynamodb_recognises_its_own_write_after_a_retry(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    class _Retried(_IdempotencyTable):
        """La primera escritura entra y el reintento del SDK ya no cumple la condición."""

        def update_item(self, **kw: Any) -> None:
            super().update_item(**kw)
            raise _ClientError("ConditionalCheckFailedException")

    store = _dynamo_idempotency(monkeypatch, _Retried())

    assert store.replace_result(
        tenant,
        "scope",
        "k",
        {"n": "a"},
        expected=None,
    )


def test_firestore_contention_replaces_nothing(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    fake = _firestore(monkeypatch)
    fake.always_abort = True
    store = gcp_persistence.FirestoreIdempotencyStore(Settings())

    replaced = store.replace_result(
        tenant,
        "scope",
        "k",
        {"n": "a"},
        expected=None,
    )

    assert replaced is False and fake.docs == {}


def test_firestore_detects_a_write_that_lands_during_the_transaction(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    fake = _firestore(monkeypatch)
    store = gcp_persistence.FirestoreIdempotencyStore(Settings())
    store.record_result(tenant, "scope", "k", {"n": "a"})

    def another_writer() -> None:
        store.record_result(tenant, "scope", "k", {"n": "b"})

    # Entra entre la lectura y la confirmación: solo lo ve una lectura hecha en la transacción.
    fake.before_commit = another_writer

    replaced = store.replace_result(
        tenant,
        "scope",
        "k",
        {"n": "c"},
        expected={"n": "a"},
    )

    assert replaced is False
    assert store.result_for(tenant, "scope", "k") == {"n": "b"}


def test_firestore_keeps_the_expiry_of_a_reserved_key(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    fake = _firestore(monkeypatch)
    store = gcp_persistence.FirestoreIdempotencyStore(Settings())
    assert store.reserve(tenant, "scope", "k") is True
    ((path, reserved),) = fake.docs.items()
    expires_at = reserved["expires_at"]

    assert store.replace_result(
        tenant,
        "scope",
        "k",
        {"n": "a"},
        expected=None,
    )

    assert fake.docs[path] == {"expires_at": expires_at, "result": {"n": "a"}}


def test_in_memory_replace_keeps_a_live_expiry_and_renews_an_expired_one(
    tenant: TenantId,
) -> None:
    clock = [0.0]
    store = inmemory.InMemoryIdempotencyStore(clock=lambda: clock[0])

    def replace(result: dict[str, Any], expected: dict[str, Any] | None) -> bool:
        return store.replace_result(
            tenant,
            "scope",
            "k",
            result,
            expected=expected,
        )

    assert store.reserve(tenant, "scope", "k", ttl_seconds=10) is True
    assert replace({"n": "a"}, None)
    clock[0] = 9.0
    assert replace({"n": "b"}, {"n": "a"})
    clock[0] = 11.0
    # La caducidad de la reserva se conservó.
    assert store.result_for(tenant, "scope", "k") is None
    # Vencida equivale a `None`, y lo escrito vuelve a leerse.
    assert replace({"n": "c"}, {"n": "b"}) is False
    assert replace({"n": "d"}, None)
    assert store.result_for(tenant, "scope", "k") == {"n": "d"}


def test_capability_registry_contract(tenant: TenantId) -> None:
    from onboarding_generico.domain.enums import Capability
    from onboarding_generico.domain.value_objects import ProviderRef

    registry = inmemory.InMemoryCapabilityRegistry()
    registry.register_provider(
        Capability.OCR_DOCUMENT,
        ProviderRef("textract_ocr", "1.5.2"),
        countries=["MX", "BO"],
        document_types=["*"],
    )
    registry.register_provider(
        Capability.OCR_DOCUMENT,
        ProviderRef("documentai_ocr", "1.0.0"),
        countries=["*"],
        document_types=["*"],
        active=False,
    )
    assert registry.is_registered(Capability.OCR_DOCUMENT, "documentai_ocr") is True
    assert registry.is_active(Capability.OCR_DOCUMENT, "documentai_ocr") is False

    # Sin vínculo del tenant, la resolución es vacía: `CapabilityNotProvisioned`.
    assert (
        registry.resolve_provider(
            tenant, Capability.OCR_DOCUMENT, country="MX", document_type="INE_2019"
        )
        == ()
    )

    registry.bind_tenant(
        tenant, Capability.OCR_DOCUMENT, primary="textract_ocr", fallbacks=["documentai_ocr"]
    )
    chain = registry.resolve_provider(
        tenant, Capability.OCR_DOCUMENT, country="MX", document_type="INE_2019"
    )
    # El proveedor inactivo se descarta de la cadena.
    assert [p.provider_id for p in chain] == ["textract_ocr"]
    # Y el país no cubierto también.
    assert (
        registry.resolve_provider(
            tenant, Capability.OCR_DOCUMENT, country="FR", document_type="PASSPORT"
        )
        == ()
    )
    assert Capability.OCR_DOCUMENT in registry.tenant_capabilities(tenant)


@pytest.fixture(params=["memoria", "dynamodb", "firestore"])
def registry(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> CapabilityRegistryRepository:
    if request.param == "memoria":
        return inmemory.InMemoryCapabilityRegistry()
    if request.param == "dynamodb":
        table = _RegistryResource()
        monkeypatch.setattr(dynamo_persistence, "resource", lambda service, region: table)
        return dynamo_persistence.DynamoDbCapabilityRegistry(Settings())
    fake = FakeFirestore()
    monkeypatch.setattr(gcp_persistence, "firestore_client", lambda *a: fake)
    return gcp_persistence.FirestoreCapabilityRegistry(Settings())


def test_an_active_wildcard_provider_covers_every_country(
    registry: CapabilityRegistryRepository, tenant: TenantId
) -> None:
    from onboarding_generico.domain.enums import Capability
    from onboarding_generico.domain.value_objects import ProviderRef

    registry.register_provider(
        Capability.OCR_DOCUMENT,
        ProviderRef("global_ocr", "1.0.0"),
        countries=["*"],
        document_types=["*"],
    )
    registry.bind_tenant(tenant, Capability.OCR_DOCUMENT, primary="global_ocr")
    chain = registry.resolve_provider(
        tenant, Capability.OCR_DOCUMENT, country="FR", document_type="PASSPORT"
    )
    assert [p.provider_id for p in chain] == ["global_ocr"]


def test_saga_resume_is_idempotent(tenant: TenantId) -> None:
    """Eventarc no garantiza orden ni replay: reanudar dos veces no avanza dos."""
    saga = inmemory.InMemorySaga()
    handle = saga.start_verification(tenant, SessionId.generate(), plan={"content_hash": "h"})
    token = saga.await_manual_decision(handle, reason="FACE_GREY_BAND")
    assert saga.status(handle).suspended is True
    saga.resume(token, {"outcome": "APPROVED"})
    saga.resume(token, {"outcome": "REJECTED"})
    status = saga.status(handle)
    assert status.state == "RUNNING"
    assert status.context["outcome"] == "APPROVED"


def test_saga_rejects_binaries_in_the_context(tenant: TenantId) -> None:
    """Ningún binario puede viajar por el estado del orquestador."""
    from onboarding_generico.errors import ValidationError

    saga = inmemory.InMemorySaga()
    with pytest.raises(ValidationError):
        saga.start_verification(
            tenant, SessionId.generate(), plan={}, context={"image": b"\x00" * 10}
        )


def test_event_bus_deduplicates_and_orders(tenant: TenantId) -> None:
    from onboarding_generico.ports.events_bus import IntegrationEvent

    bus = inmemory.InMemoryEventBus()
    events = [
        IntegrationEvent(
            event_id=f"e{i}",
            event_type="og.step.completed",
            tenant_id=tenant.value,
            session_id="s1",
            sequence=i,
            occurred_at="2026-08-21T00:00:00Z",
        )
        for i in (2, 0, 1)
    ]
    bus.publish_batch(events)
    bus.publish(events[0])  # republicación: consumidor idempotente
    published = bus.published_for(tenant, "s1")
    assert [e.sequence for e in published] == [0, 1, 2]


def test_telemetry_rejects_forbidden_dimensions() -> None:
    """Una dimensión `subject_ref` convertiría la telemetría en un índice de personas."""
    from onboarding_generico.errors import ValidationError

    telemetry = inmemory.InMemoryTelemetry()
    telemetry.increment("sessions", dimensions={"country": "MX"})
    with pytest.raises(ValidationError):
        telemetry.increment("sessions", dimensions={"subject_ref": "subj-1"})
    with pytest.raises(ValidationError):
        telemetry.observe("latency", 1.0, dimensions={"session_id": "s1"})
    assert telemetry.snapshot()["sessions{country=MX}"] == 1.0


def test_config_provider_enforces_bolivian_rule(tenant: TenantId) -> None:
    """Regla codificada en el motor, no una nota en un manual."""
    from onboarding_generico.errors import ConfigurationError

    config = inmemory.InMemoryConfigProvider()
    config.register_tenant(tenant, {"jurisdiction": "BO", "decision_issuer": "MIDDLEWARE"})
    with pytest.raises(ConfigurationError):
        config.get_decision_issuer(tenant)


@pytest.fixture(params=["memoria", "dynamodb", "firestore"])
def tenant_provider(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """El proveedor de configuración y la forma de darle de alta un inquilino."""
    if request.param == "memoria":
        memory = inmemory.InMemoryConfigProvider()
        return memory, memory.register_tenant
    if request.param == "dynamodb":
        table = _Resource()
        monkeypatch.setattr(dynamo_config, "resource", lambda service, region: table)
        dynamo = dynamo_config.DynamoDbConfigProvider(Settings())
        return dynamo, dynamo.put_tenant_config
    fake = FakeFirestore()
    monkeypatch.setattr(gcp_config, "firestore_client", lambda *a: fake)
    firestore = gcp_config.FirestoreConfigProvider(Settings())
    return firestore, firestore.put_tenant_config


@pytest.mark.parametrize(
    "jurisdiction",
    ["\uff22\uff2f", "\u0412\u041e", "B\u200bO", "BO\u200b", "B0", "BOL", "", None, 591],
    ids=[
        "ancho-completo",
        "cirilico",
        "cero-dentro",
        "cero-final",
        "cifra",
        "tres",
        "vacia",
        "nula",
        "numero",
    ],
)
def test_config_provider_rejects_a_jurisdiction_that_is_not_two_ascii_letters(
    tenant_provider: Any, tenant: TenantId, jurisdiction: object
) -> None:
    from onboarding_generico.errors import ConfigurationError

    provider, register = tenant_provider
    register(tenant, {"jurisdiction": jurisdiction, "decision_issuer": "MIDDLEWARE"})

    with pytest.raises(ConfigurationError):
        provider.get_tenant_config(tenant)
    with pytest.raises(ConfigurationError):
        provider.get_decision_issuer(tenant)


@pytest.mark.parametrize("jurisdiction", ["MX", " py ", "Mx"])
def test_config_provider_accepts_two_ascii_letters_with_spaces_and_any_case(
    tenant_provider: Any, tenant: TenantId, jurisdiction: str
) -> None:
    provider, register = tenant_provider
    register(tenant, {"jurisdiction": jurisdiction})

    assert provider.get_tenant_config(tenant)["jurisdiction"] == jurisdiction


def test_secrets_provider_never_returns_a_silent_default() -> None:
    from onboarding_generico.errors import ConfigurationError

    secrets = inmemory.InMemorySecretsProvider()
    with pytest.raises(ConfigurationError):
        secrets.get_secret("og/no/existe")
    secrets.set_secret("og/liveness/api-key", "ficticio")
    assert secrets.get_secret("og/liveness/api-key") == "ficticio"


def test_authorization_rejects_unknown_actions(tenant: TenantId) -> None:
    from onboarding_generico.errors import AuthorizationError, ConfigurationError

    authorization = inmemory.InMemoryAuthorizationProvider()
    with pytest.raises(ConfigurationError):
        authorization.grant("svc", tenant, ["accion:inventada"])
    authorization.grant("svc", tenant, ["session:create"])
    assert authorization.authorize("svc", tenant, "session:create") is True
    assert authorization.authorize("svc", TenantId("globex"), "session:create") is False
    with pytest.raises(AuthorizationError):
        authorization.assert_authorized("svc", tenant, "tenant:purge")


# --------------------------------------------------------------------------
# Pruebas de arquitectura
# --------------------------------------------------------------------------


def test_importing_the_package_never_requires_a_cloud_sdk() -> None:
    """Ningún módulo puede importar `boto3` o `google-cloud-*` a nivel de módulo."""
    failures: list[str] = []
    for module in pkgutil.walk_packages(onboarding_generico.__path__, "onboarding_generico."):
        try:
            importlib.import_module(module.name)
        except Exception as exc:
            failures.append(f"{module.name}: {type(exc).__name__}: {exc}")
    assert failures == []


def test_no_cloud_sdk_is_loaded_after_importing_everything() -> None:
    for forbidden in ("boto3", "botocore", "google.cloud", "onnxruntime", "cv2"):
        assert forbidden not in sys.modules, f"{forbidden} se cargó al importar el paquete"


@pytest.mark.parametrize("package", ["domain", "ports", "composer", "application", "crypto"])
def test_the_core_does_not_import_adapters(package: str) -> None:
    """El núcleo no puede conocer a ningún adaptador ni a ningún SDK."""
    root = Path(onboarding_generico.__path__[0]) / package
    offending: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle in ("import boto3", "from boto3", "google.cloud", "import cv2", "onnxruntime"):
            if needle in text:
                offending.append(f"{path.name}: {needle}")
    assert offending == []


def test_repository_port_exposes_no_dynamodb_primitives() -> None:
    """Un puerto acoplado a DynamoDB haría inviable el adaptador de Firestore.

    Se inspecciona la **superficie**: nombres de método y de parámetro. Los
    docstrings sí nombran esas primitivas, precisamente para advertir de que
    no deben aparecer aquí.
    """
    from onboarding_generico.ports.repository import FlowSpecRepository

    forbidden = (
        "begins_with",
        "condition_expression",
        "key_condition",
        "gsi",
        "partition_key",
        "sort_key",
        "sk",
        "pk",
        "index_name",
        "projection_expression",
        "exclusive_start_key",
        "last_evaluated_key",
    )
    # Además de recorrer los métodos abstractos, se fija la firma de `list_by_subject`.
    listing = inspect.signature(SessionRepository.list_by_subject).parameters
    assert list(listing) == ["self", "tenant_id", "subject"]
    surface: list[str] = ["list_by_subject", *listing]
    for port in (
        SessionRepository,
        CapabilityRegistryRepository,
        MutexLock,
        IdempotencyStore,
        FlowSpecRepository,
    ):
        for name in port.__abstractmethods__:
            surface.append(name.lower())
            surface.extend(
                parameter.lower() for parameter in inspect.signature(getattr(port, name)).parameters
            )
    for token in forbidden:
        assert token not in surface, f"el puerto de repositorio expone '{token}'"


def test_provisioning_port_exposes_no_dynamodb_primitives() -> None:
    """El plano de control tampoco puede hablar de claves, consultas ni tablas."""
    from onboarding_generico.ports.provisioning import ProvisioningRepository

    surface = {
        name: sorted(inspect.signature(getattr(ProvisioningRepository, name)).parameters)
        for name in ProvisioningRepository.__abstractmethods__
    }
    assert surface == {
        "snapshot": ["self"],
        "apply": ["changes", "expected_revision", "self"],
        "verify_history": ["self"],
    }


def test_field_policy_forbids_pii_in_index_keys() -> None:
    from onboarding_generico.crypto.field_policy import default_policy
    from onboarding_generico.errors import ValidationError

    policy = default_policy()
    policy.assert_keys_are_safe(["tenant_id", "session_id", "state", "created_at"])
    with pytest.raises(ValidationError):
        policy.assert_keys_are_safe(["id_number"])


# --------------------------------------------------------------------------
# Revisión humana: las mismas reglas en todos los adaptadores
# --------------------------------------------------------------------------

_ACME, _OTHER = TenantId("acme"), TenantId("otro")
_SESSION, _SESSION_2 = SessionId("a" * 32), SessionId("b" * 32)


@pytest.fixture(params=["memoria", "dynamodb", "firestore"])
def review(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> HumanReviewPort:
    """Memoria, DynamoDB sobre la tabla de prueba y Firestore sobre su doble."""
    if request.param == "memoria":
        return inmemory.InMemoryHumanReview()
    if request.param == "firestore":
        install_firestore_review(monkeypatch, gcp_review)
        return gcp_review.FirestoreHumanReview(Settings())
    fake = _Resource()
    monkeypatch.setattr(dynamo_review, "resource", lambda service, region: fake)
    return dynamo_review.DynamoDbHumanReview(Settings())


def _open(review: HumanReviewPort, priority: int = 50) -> str:
    return review.open_case(_ACME, _SESSION, reasons=["R1"], priority=priority).case_id


def _close(review: HumanReviewPort, case_id: str, reviewer: str, tenant: TenantId = _ACME) -> None:
    review.resolve(tenant, case_id, outcome=DecisionOutcome.APPROVED, reviewer=reviewer)


def _state(review: HumanReviewPort, case_id: str) -> tuple[str, str | None]:
    case = review.get_case(_ACME, case_id)
    assert case is not None
    return case.state, case.assigned_to


def test_review_an_unassigned_case_cannot_be_resolved(review: HumanReviewPort) -> None:
    case_id = _open(review)
    with pytest.raises(DomainError):
        _close(review, case_id, "ana")
    assert _state(review, case_id) == ("PENDING_REVIEW", None)


def test_review_only_the_assignee_resolves(review: HumanReviewPort) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    with pytest.raises(DomainError):
        _close(review, case_id, "bea")
    assert _state(review, case_id) == ("IN_REVIEW", "ana")


def test_review_a_case_is_resolved_once(review: HumanReviewPort) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    _close(review, case_id, "ana")
    with pytest.raises(DomainError):
        _close(review, case_id, "ana")
    with pytest.raises(DomainError):
        review.release_case(_ACME, case_id)
    assert _state(review, case_id) == ("RESOLVED", "ana")


def test_review_an_assigned_case_is_not_handed_out_again(review: HumanReviewPort) -> None:
    case_id = _open(review)
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.case_id == case_id
    assert review.next_case(_ACME, "bea") is None


def test_review_a_released_case_changes_hands(review: HumanReviewPort) -> None:
    case_id = _open(review)
    review.next_case(_ACME, "ana")
    assert review.release_case(_ACME, case_id).assigned_to is None
    with pytest.raises(DomainError):
        _close(review, case_id, "ana")
    review.next_case(_ACME, "bea")
    with pytest.raises(DomainError):
        _close(review, case_id, "ana")
    _close(review, case_id, "bea")


def test_review_an_unknown_case_is_rejected(review: HumanReviewPort) -> None:
    with pytest.raises(DomainError):
        _close(review, "rev-acme-nada", "ana")
    with pytest.raises(DomainError):
        review.release_case(_ACME, "rev-acme-nada")


def test_review_discarding_is_by_identifier_and_repeatable(review: HumanReviewPort) -> None:
    mine, kept = _open(review), _open(review)
    other = review.open_case(_ACME, _SESSION_2, reasons=["R1"]).case_id
    review.discard_case(_ACME, mine)
    review.discard_case(_ACME, mine)
    assert review.get_case(_ACME, mine) is None and review.get_case(_ACME, kept) is not None
    assert review.discard_session_cases(_ACME, _SESSION) == 1
    assert review.discard_session_cases(_ACME, _SESSION) == 0
    assert review.get_case(_ACME, other) is not None


def test_review_another_tenant_cannot_see_or_touch_a_case(review: HumanReviewPort) -> None:
    case_id = _open(review)
    assert review.get_case(_OTHER, case_id) is None
    assert review.next_case(_OTHER, "ana") is None
    with pytest.raises(DomainError):
        review.release_case(_OTHER, case_id)
    review.next_case(_ACME, "ana")
    with pytest.raises(DomainError):
        _close(review, case_id, "ana", tenant=_OTHER)
    review.discard_case(_OTHER, case_id)
    assert review.discard_session_cases(_OTHER, _SESSION) == 0
    assert dict(review.pending_count(_OTHER)) == {}
    assert _state(review, case_id) == ("IN_REVIEW", "ana")


def test_review_the_queue_goes_by_priority_and_counts_by_state(review: HumanReviewPort) -> None:
    _open(review, priority=10)
    high = _open(review, priority=90)
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.case_id == high
    assert dict(review.pending_count(_ACME)) == {"PENDING_REVIEW": 1, "IN_REVIEW": 1}
    with pytest.raises(ValidationError):
        _open(review, priority=-1)


def test_the_catalog_contract_holds_for_every_registry(
    registry: CapabilityRegistryRepository, tenant: TenantId
) -> None:
    from onboarding_generico.domain.enums import Capability
    from onboarding_generico.domain.value_objects import ProviderRef

    ocr = Capability.OCR_DOCUMENT
    registry.register_provider(
        ocr, ProviderRef("primary_ocr", "1.0.0"), countries=["MX", "PY"], document_types=["*"]
    )
    registry.register_provider(
        ocr, ProviderRef("off_ocr", "1.0.0"), countries=["*"], document_types=["*"], active=False
    )
    assert registry.is_registered(ocr, "off_ocr")
    assert not registry.is_active(ocr, "off_ocr")
    registry.bind_tenant(tenant, ocr, primary="off_ocr", fallbacks=["primary_ocr"])

    def chain(country: str) -> list[tuple[str, str]]:
        resolved = registry.resolve_provider(tenant, ocr, country=country, document_type="PASSPORT")
        return [(p.provider_id, p.version) for p in resolved]

    assert chain("MX") == [("primary_ocr", "1.0.0")]
    assert chain("BO") == []
    # Registrar de nuevo reemplaza la versión y la cobertura anteriores.
    registry.register_provider(
        ocr, ProviderRef("primary_ocr", "2.0.0"), countries=["BO"], document_types=["PASSPORT"]
    )
    assert chain("BO") == [("primary_ocr", "2.0.0")]
    assert chain("MX") == []
    listed = registry.list_providers(ocr, country="BO", document_type="INE_2019")
    assert listed == ()


@pytest.fixture(params=["memoria", "s3", "gcs"])
def slot_storage(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Los tres almacenes; los de nube, con dos depósitos."""
    if request.param == "memoria":
        return inmemory.InMemoryObjectStorage()
    if request.param == "gcs":
        gcs = _Gcs()
        monkeypatch.setattr(gcp_persistence, "storage_client", lambda project: gcs)
        return gcp_persistence.GcsObjectStorage(
            Settings(artifact_bucket=DOCS, biometrics_bucket=BIO)
        )
    fake = _FakeS3()
    monkeypatch.setattr(dynamo_persistence, "client", lambda service, region: fake)
    return dynamo_persistence.S3ObjectStorage(
        load_settings(
            {
                "OG_ARTIFACT_BUCKET": DOCS,
                "OG_BIOMETRICS_BUCKET": BIO,
                "OG_STORAGE_KMS_KEY_ARN": KMS_ARN,
            }
        )
    )


def test_deleting_a_slot_takes_all_its_keys_and_no_other(slot_storage: Any) -> None:
    base = f"sessions/{_SESSION.value}"
    gone = ("SELFIE", "SELFIE-1a2b")
    kept = ("DOC_FRONT", "SELFIEX", "LIVENESS_REFERENCE-1")
    refs = {
        name: slot_storage.put(_ACME, f"{base}/{name}", name.encode()) for name in (*gone, *kept)
    }
    other = slot_storage.put(_OTHER, f"{base}/SELFIE", b"otro")

    assert slot_storage.delete_session_slot(_ACME, _SESSION, ArtifactSlot.SELFIE) == 2

    assert [slot_storage.exists(_ACME, refs[name]) for name in gone] == [False, False]
    assert all(slot_storage.exists(_ACME, refs[name]) for name in kept)
    assert slot_storage.exists(_OTHER, other)
    assert slot_storage.delete_session_slot(_ACME, _SESSION, ArtifactSlot.SELFIE) == 0


_DETAILS = (
    ReviewReason("MISSING_REQUIRED_EVIDENCE", kind=EvidenceKind.MRZ),
    ReviewReason("STEP_NOT_EXECUTED", capability=Capability.AML_SCREENING),
    ReviewReason(
        "DOC_INCOHERENT",
        kind=EvidenceKind.CROSS_FIELD,
        field_name=ReviewField.DOCUMENT_NUMBER,
    ),
)


def _detailed(review: HumanReviewPort) -> str:
    return review.open_case(
        _ACME, _SESSION, reasons=[d.code for d in _DETAILS], reason_details=_DETAILS
    ).case_id


def test_review_the_reason_details_survive_the_whole_case(review: HumanReviewPort) -> None:
    case_id = _detailed(review)

    def stored() -> tuple[ReviewReason, ...]:
        case = review.get_case(_ACME, case_id)
        assert case is not None
        return case.reason_details

    assert stored() == _DETAILS
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.reason_details == _DETAILS == stored()
    assert review.release_case(_ACME, case_id).reason_details == _DETAILS == stored()
    review.next_case(_ACME, "ana")
    _close(review, case_id, "ana")
    assert stored() == _DETAILS
    assert all(isinstance(d.kind, EvidenceKind | None) for d in stored())


@pytest.mark.parametrize(
    ("module", "adapter"),
    [(dynamo_review, "dynamodb"), (gcp_review, "firestore")],
    ids=["dynamodb", "firestore"],
)
def test_review_a_case_stored_without_details_is_still_read(
    module: Any, adapter: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Los casos guardados antes de `reason_details` no traen la clave."""

    def _old_shape(value: Any) -> dict[str, Any]:
        return {k: v for k, v in asdict(value).items() if k != "reason_details"}

    monkeypatch.setattr(module, "asdict", _old_shape)
    if adapter == "firestore":
        install_firestore_review(monkeypatch, gcp_review)
        review: HumanReviewPort = gcp_review.FirestoreHumanReview(Settings())
    else:
        fake = _Resource()
        monkeypatch.setattr(dynamo_review, "resource", lambda service, region: fake)
        review = dynamo_review.DynamoDbHumanReview(Settings())
    case_id = _open(review)
    case = review.get_case(_ACME, case_id)
    assert case is not None and case.reasons == ("R1",) and case.reason_details == ()
    taken = review.next_case(_ACME, "ana")
    assert taken is not None and taken.reason_details == ()


@pytest.mark.parametrize(
    "values",
    [
        {"code": "Juana Perez 4567890"},
        {"code": "R1\n"},
        {"code": "A" * 65},
        {"code": None},
        {"code": "R1", "kind": "Juana Perez 4567890"},
        {"code": "R1", "capability": "Juana Perez 4567890"},
        {"code": "R1", "field_name": "Juana Perez 4567890"},
        {"code": "R1", "field_name": "birth_date"},
    ],
    ids=repr,
)
def test_review_a_reason_admits_no_free_text(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as excinfo:
        ReviewReason(**values)
    assert "Juana" not in str(excinfo.value)
    assert "Juana" not in repr(excinfo.value.details)


@pytest.mark.parametrize("adapter", ["dynamodb", "firestore"])
def test_review_a_stored_detail_with_an_unknown_key_is_rejected_without_repeating_it(
    adapter: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = gcp_review if adapter == "firestore" else dynamo_review

    def _tampered(value: Any) -> dict[str, Any]:
        document = asdict(value)
        for detail in document.get("reason_details", ()):
            detail["Juana Perez"] = "4567890"
        return document

    monkeypatch.setattr(module, "asdict", _tampered)
    if adapter == "firestore":
        install_firestore_review(monkeypatch, gcp_review)
        review: HumanReviewPort = gcp_review.FirestoreHumanReview(Settings())
    else:
        fake = _Resource()
        monkeypatch.setattr(dynamo_review, "resource", lambda service, region: fake)
        review = dynamo_review.DynamoDbHumanReview(Settings())
    case_id = _detailed(review)
    with pytest.raises(ValidationError) as excinfo:
        review.get_case(_ACME, case_id)
    shown = f"{excinfo.value} {excinfo.value.details}"
    assert "Juana" not in shown and "4567890" not in shown
