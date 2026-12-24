"""Tras una purga, ninguna dirección de subida entregada puede dejar contenido."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from offboarding_support import requested_long_ago, suspend
from test_aws_storage_delete_prefix import BIO, DOCS, KMS_ARN, _FakeS3
from test_flow_variants import PRINCIPAL, _Client

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.gcp import persistence as gcp
from onboarding_generico.application import (
    PurgeCommand,
    PurgeTenantData,
    RequestUploadCommand,
    RequestUploadTarget,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import ConcurrencyError, OnboardingError

SID = "a" * 32
KEY = f"sessions/{SID}/SELFIE"
SCOPED = f"tenants/acme/{KEY}"
OTHER_KEY = f"tenants/acme/{KEY}-0123456789abcdef"


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    container.authorization.grant(PRINCIPAL, tenant, "*")  # type: ignore[attr-defined]
    return _Client(container, tenant)


def _purge(client: _Client, *, offboarding: bool = False) -> Any:
    if offboarding:
        # La baja exige suspensión; el pedido ya tiene antigüedad para que pudiera cerrarse.
        suspend(client.c, client.tenant)
        requested_long_ago(client.c, client.tenant)
    return PurgeTenantData(client.c).execute(
        PurgeCommand(
            tenant_id=client.tenant.value,
            principal=PRINCIPAL,
            session_id=None if offboarding else client.session_id,
            shred_tenant_key=offboarding,
        )
    )


def _issued_urls(client: _Client) -> list[str]:
    """Las direcciones de la creación, sin usar, y una pedida después."""
    extra = RequestUploadTarget(client.c).execute(
        RequestUploadCommand(
            tenant_id=client.tenant.value,
            session_id=client.session_id,
            slot="DOC_FRONT",
            principal=PRINCIPAL,
        )
    )
    return [*client.targets.values(), extra.target.url]


def _assert_nothing_gets_in(client: _Client, urls: list[str]) -> None:
    for url in urls:
        with pytest.raises(ConcurrencyError):
            client.c.storage.upload_presigned(url, b"foto-tardia")
    assert client.c.storage.object_count(client.tenant) == 0


@pytest.mark.parametrize("offboarding", [False, True])
def test_no_issued_address_leaves_content_after_a_purge(client: _Client, offboarding: bool) -> None:
    urls = _issued_urls(client)

    result = _purge(client, offboarding=offboarding)

    assert result.failed == () and result.sessions_purged == (client.session_id,)
    _assert_nothing_gets_in(client, urls)
    marker = client.session()
    assert marker.artifacts == () and "upload_keys" not in marker.attributes
    assert _purge(client).objects_deleted == 0
    _assert_nothing_gets_in(client, urls)


@pytest.mark.parametrize("moment", ["before", "after"])
def test_an_upload_around_the_seal_leaves_nothing(client: _Client, moment: str) -> None:
    urls = _issued_urls(client)
    real = client.c.storage

    class _Racing:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def seal_upload(self, tenant_id: TenantId, key: str) -> None:
            late = [u for u in urls if real.resolve_presigned(u) == f"tenants/acme/{key}"]
            if moment == "before":
                for url in late:
                    real.upload_presigned(url, b"foto-tardia")
            real.seal_upload(tenant_id, key)
            if moment == "after":
                for url in late:
                    with pytest.raises(ConcurrencyError):
                        real.upload_presigned(url, b"foto-tardia")

    object.__setattr__(client.c, "storage", _Racing())
    try:
        _purge(client)
    finally:
        object.__setattr__(client.c, "storage", real)

    _assert_nothing_gets_in(client, urls)


def test_a_seal_failure_is_reported_and_the_next_purge_completes_it(client: _Client) -> None:
    urls = _issued_urls(client)
    real = client.c.storage

    class _Down:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def seal_upload(self, tenant_id: TenantId, key: str) -> None:
            raise OnboardingError("almacén caído")

    object.__setattr__(client.c, "storage", _Down())
    try:
        result = _purge(client, offboarding=True)
    finally:
        object.__setattr__(client.c, "storage", real)

    assert result.failed == (client.session_id,) and result.key_shredded is False
    assert client.session().state is not SessionState.PURGED
    assert _purge(client).sessions_purged == (client.session_id,)
    _assert_nothing_gets_in(client, urls)


class _VersionedS3(_FakeS3):
    """Cada `put` devuelve su versión; la carga del cliente respeta `If-None-Match: *`."""

    def __init__(self) -> None:
        super().__init__()
        self.next = 100
        self.marks: set[str] = set()
        self.on_list: Any = None

    def put_object(self, **kw: Any) -> dict[str, Any]:
        self.puts.append(kw)
        self.next += 1
        self.entries[kw["Bucket"]].append((kw["Key"], f"v{self.next}", False))
        self.entries[kw["Bucket"]].sort()
        if kw.get("Body") == b"":
            self.marks.add(f"v{self.next}")
        return {"VersionId": f"v{self.next}"}

    def client_upload(self, bucket: str, key: str) -> bool:
        if any(k == key for k, _, _ in self.entries[bucket]):
            return False
        self.put_object(Bucket=bucket, Key=key)
        return True

    def list_object_versions(self, **kw: Any) -> dict[str, Any]:
        if self.on_list is not None:
            hook, self.on_list = self.on_list, None
            hook()
        page = super().list_object_versions(**kw)
        for version in page["Versions"]:
            version["Size"] = 0 if version["VersionId"] in self.marks else 4
        return page


def _s3(monkeypatch: pytest.MonkeyPatch) -> tuple[_VersionedS3, persistence.S3ObjectStorage]:
    fake = _VersionedS3()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    settings = Settings(artifact_bucket=DOCS, biometrics_bucket=BIO, storage_kms_key_arn=KMS_ARN)
    return fake, persistence.S3ObjectStorage(settings)


def test_s3_keeps_only_the_empty_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, storage = _s3(monkeypatch)
    fake.add(BIO, SCOPED, versions=4, marker=True)
    fake.add(BIO, OTHER_KEY)
    accepted: list[bool] = []
    fake.on_list = lambda: accepted.append(fake.client_upload(BIO, SCOPED))

    storage.seal_upload(TenantId("acme"), KEY)
    storage.seal_upload(TenantId("acme"), KEY)

    assert accepted == [False]
    assert [v for k, v, _ in fake.entries[BIO] if k == SCOPED] == ["v101", "v102"]
    assert any(k == OTHER_KEY for k, _, _ in fake.entries[BIO])
    assert fake.puts[0]["Body"] == b"" and "Metadata" not in fake.puts[0]
    assert fake.puts[0]["SSEKMSKeyId"] == KMS_ARN


def test_s3_reports_a_key_it_could_not_seal(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, storage = _s3(monkeypatch)
    fake.add(BIO, SCOPED)
    fake.fail_keys.add(SCOPED)
    with pytest.raises(OnboardingError):
        storage.seal_upload(TenantId("acme"), KEY)


def test_gcp_keeps_only_the_marker_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    generations: dict[tuple[str, int], bytes] = {(SCOPED, 1): b"foto", (OTHER_KEY, 2): b"otra"}
    marker = SimpleNamespace(generation=None, custom_time=None)

    def upload(data: bytes, **_: Any) -> None:
        marker.generation = 9
        generations[(SCOPED, 9)] = data

    marker.upload_from_string = upload
    bucket = SimpleNamespace(
        blob=lambda key: marker,
        list_blobs=lambda prefix, versions: [
            SimpleNamespace(name=n, generation=g, size=len(data))
            for (n, g), data in generations.items()
            if n.startswith(prefix)
        ],
        delete_blob=lambda name, generation: generations.pop((name, generation)),
    )
    storage = gcp.GcsObjectStorage(Settings())
    monkeypatch.setattr(type(storage), "_bucket", lambda self, name: bucket)

    storage.seal_upload(TenantId("acme"), KEY)

    assert generations == {(SCOPED, 9): b"", (OTHER_KEY, 2): b"otra"}
    assert marker.custom_time is not None


def test_a_retried_purge_does_not_count_previous_markers(client: _Client) -> None:
    real = client.c.storage
    failed: list[str] = []

    class _LastFails:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def seal_upload(self, tenant_id: TenantId, key: str) -> None:
            if key.endswith("DOC_FRONT") and not failed:
                failed.append(key)
                raise OnboardingError("almacén caído")
            real.seal_upload(tenant_id, key)

    object.__setattr__(client.c, "storage", _LastFails())
    try:
        assert _purge(client).failed == (client.session_id,)
        assert _purge(client).objects_deleted == 0
    finally:
        object.__setattr__(client.c, "storage", real)


@pytest.mark.parametrize("cloud", ["aws", "gcp"])
def test_cloud_adapters_delete_markers_without_counting_them(
    monkeypatch: pytest.MonkeyPatch, cloud: str
) -> None:
    if cloud == "aws":
        fake, storage = _s3(monkeypatch)
        rows = [
            {"Key": SCOPED, "VersionId": "marca", "Size": 0},
            {"Key": OTHER_KEY, "VersionId": "foto", "Size": 4},
        ]
        monkeypatch.setattr(
            fake,
            "list_object_versions",
            lambda **kw: {"Versions": rows if kw["Bucket"] == BIO else []},
        )
        monkeypatch.setattr(fake, "delete_objects", lambda **kw: {})
        assert storage.delete_prefix(TenantId("acme"), f"sessions/{SID}/") == 1
        return
    removed: list[str] = []
    bucket = SimpleNamespace(
        list_blobs=lambda prefix, versions: [
            SimpleNamespace(name=SCOPED, generation=1, size=0),
            SimpleNamespace(name=OTHER_KEY, generation=2, size=4),
        ],
        delete_blob=lambda name, generation: removed.append(name),
    )
    store = gcp.GcsObjectStorage(Settings())
    monkeypatch.setattr(type(store), "_bucket", lambda self, name: bucket)
    assert store.delete_prefix(TenantId("acme"), f"sessions/{SID}/") == 1
    assert removed == [SCOPED, OTHER_KEY]


def test_two_interleaved_s3_seals_leave_the_key_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake, storage = _s3(monkeypatch)
    fake.add(BIO, SCOPED)
    # El segundo sellado corre entero entre la marca y el borrado del primero.
    fake.on_list = lambda: storage.seal_upload(TenantId("acme"), KEY)

    storage.seal_upload(TenantId("acme"), KEY)

    remaining = [v for k, v, _ in fake.entries[BIO] if k == SCOPED]
    assert remaining and set(remaining) <= fake.marks
    assert fake.client_upload(BIO, SCOPED) is False


def test_two_interleaved_gcp_seals_leave_the_key_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    generations: dict[int, bytes] = {1: b"foto"}
    hooks: list[Any] = []

    def upload(data: bytes, **_: Any) -> None:
        generations[max(generations, default=1) + 1] = data

    def list_blobs(prefix: str, versions: bool) -> list[Any]:
        if hooks:
            hooks.pop()()
        return [
            SimpleNamespace(name=SCOPED, generation=g, size=len(data))
            for g, data in generations.items()
        ]

    bucket = SimpleNamespace(
        blob=lambda key: SimpleNamespace(upload_from_string=upload, custom_time=None),
        list_blobs=list_blobs,
        delete_blob=lambda name, generation: generations.pop(generation),
    )
    storage = gcp.GcsObjectStorage(Settings())
    monkeypatch.setattr(type(storage), "_bucket", lambda self, name: bucket)
    hooks.append(lambda: storage.seal_upload(TenantId("acme"), KEY))

    storage.seal_upload(TenantId("acme"), KEY)

    assert generations and set(generations.values()) == {b""}


def test_two_interleaved_memory_seals_leave_the_key_closed(container: Container) -> None:
    storage = container.storage
    url = storage.presign_put(TenantId("acme"), KEY).url
    for _ in range(2):
        storage.seal_upload(TenantId("acme"), KEY)
    with pytest.raises(ConcurrencyError):
        storage.upload_presigned(url, b"foto")  # type: ignore[attr-defined]
    assert storage.object_count(TenantId("acme")) == 0  # type: ignore[attr-defined]
