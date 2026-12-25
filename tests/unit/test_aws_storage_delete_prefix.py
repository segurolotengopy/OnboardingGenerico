"""Depósitos separados y `delete_prefix` de `S3ObjectStorage`, con un S3 hecho a mano."""

from __future__ import annotations

import io
import json
import logging
import traceback
from collections.abc import Iterator
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import S3ObjectStorage
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    MissingDependencyError,
    ObjectNotFoundError,
    OnboardingError,
    ProviderUnavailableError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.observability import configure_logging

KMS_ARN = "arn:aws:kms:us-east-1:111122223333:key/11111111-2222-3333-4444-555555555555"
DOCS = "og-docs"
BIO = "og-bio"
TENANT = TenantId("acme")
SID = "a" * 32


class _S3Error(Exception):
    """Misma forma que `botocore.exceptions.ClientError`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _FakeS3:
    """S3 versionado: cada clave tiene versiones y marcadores de borrado; páginas de 3."""

    def __init__(self, page_size: int = 3) -> None:
        self.page_size = page_size
        # bucket -> lista ordenada de (key, version_id, es_marcador)
        self.entries: dict[str, list[tuple[str, str, bool]]] = {DOCS: [], BIO: []}
        self.puts: list[dict[str, Any]] = []
        self.presigns: list[dict[str, Any]] = []
        self.delete_calls: list[tuple[str, int]] = []
        self.fail_keys: set[str] = set()

    def add(self, bucket: str, key: str, versions: int = 1, marker: bool = False) -> None:
        for n in range(versions):
            self.entries[bucket].append((key, f"v{n}", False))
        if marker:
            self.entries[bucket].append((key, "dm", True))
        self.entries[bucket].sort()

    def put_object(self, **kw: Any) -> dict[str, Any]:
        self.puts.append(kw)
        self.add(kw["Bucket"], kw["Key"])
        return {}

    def get_object(self, **kw: Any) -> dict[str, Any]:
        found = [e for e in self.entries[kw["Bucket"]] if e[0] == kw["Key"] and not e[2]]
        if not found:
            raise _S3Error("NoSuchKey")
        return {"Body": _Body(b"datos")}

    def head_object(self, **kw: Any) -> dict[str, Any]:
        try:
            self.get_object(**kw)
        except _S3Error as exc:
            raise _S3Error("404") from exc  # `HeadObject` no tiene cuerpo de error
        return {}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        live = [
            e[0] for e in self.entries[kw["Bucket"]] if e[0].startswith(kw["Prefix"]) and not e[2]
        ]
        keys = sorted(dict.fromkeys(live))[: kw["MaxKeys"]]
        return {"Contents": [{"Key": key} for key in keys]} if keys else {}

    def generate_presigned_url(self, method: str, **kw: Any) -> str:
        self.presigns.append({"method": method, **kw["Params"]})
        return "https://example.invalid/url"

    def list_object_versions(self, **kw: Any) -> dict[str, Any]:
        rows = [e for e in self.entries[kw["Bucket"]] if e[0].startswith(kw["Prefix"])]
        start = 0
        if "KeyMarker" in kw:
            marker = (kw["KeyMarker"], kw["VersionIdMarker"])
            start = sum(1 for e in rows if (e[0], e[1]) <= marker)
        page = rows[start : start + self.page_size]
        out: dict[str, Any] = {
            "Versions": [{"Key": k, "VersionId": v} for k, v, m in page if not m],
            "DeleteMarkers": [{"Key": k, "VersionId": v} for k, v, m in page if m],
            "IsTruncated": start + self.page_size < len(rows),
        }
        if out["IsTruncated"]:
            out["NextKeyMarker"], out["NextVersionIdMarker"] = page[-1][0], page[-1][1]
        return out

    def delete_objects(self, **kw: Any) -> dict[str, Any]:
        objects = kw["Delete"]["Objects"]
        assert len(objects) <= 1000
        self.delete_calls.append((kw["Bucket"], len(objects)))
        errors = []
        for obj in objects:
            if obj["Key"] in self.fail_keys:
                errors.append({"Key": obj["Key"], "Code": "AccessDenied"})
                continue
            entry = [
                e
                for e in self.entries[kw["Bucket"]]
                if e[0] == obj["Key"] and e[1] == obj.get("VersionId", "")
            ]
            if "VersionId" in obj:
                self.entries[kw["Bucket"]].remove(entry[0])
            else:  # sin VersionId solo crea un marcador: no borra de verdad
                self.entries[kw["Bucket"]].append((obj["Key"], "dm", True))
        return {"Errors": errors} if errors else {}


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self, amt: int | None = None) -> bytes:
        return self._data[:amt]


@pytest.fixture()
def s3(monkeypatch: pytest.MonkeyPatch) -> _FakeS3:
    fake = _FakeS3()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    return fake


def _storage(biometrics: str = BIO) -> S3ObjectStorage:
    return S3ObjectStorage(
        Settings(artifact_bucket=DOCS, biometrics_bucket=biometrics, storage_kms_key_arn=KMS_ARN)
    )


def _ref(bucket: str, key: str) -> ObjectRef:
    import hashlib

    return ObjectRef.build(
        scheme="s3", bucket=bucket, key=key, sha256=hashlib.sha256(b"datos").hexdigest()
    )


def test_bucket_setting_reads_env_and_falls_back() -> None:
    assert (
        load_settings(
            {"OG_ARTIFACT_BUCKET": "a", "OG_BIOMETRICS_BUCKET": "b"}
        ).biometrics_bucket_name
        == "b"
    )
    assert load_settings({"OG_ARTIFACT_BUCKET": "a"}).biometrics_bucket_name == "a"


@pytest.mark.parametrize(
    ("slot", "bucket"),
    [
        ("DOC_FRONT", DOCS),
        ("DOC_BACK", DOCS),
        ("PROOF_OF_ADDRESS", DOCS),
        ("SELFIE", BIO),
        ("LIVENESS_VIDEO", BIO),
        ("LIVENESS_REFERENCE", BIO),
        ("LIVENESS_REFERENCE-2", BIO),
    ],
)
def test_write_read_presign_and_delete_resolve_the_same_bucket(
    s3: _FakeS3, slot: str, bucket: str
) -> None:
    storage = _storage()
    key = f"sessions/{SID}/{slot}"
    ref = storage.put(TENANT, key, b"datos")
    assert s3.puts[0]["Bucket"] == bucket and ref.bucket == bucket
    assert storage.get(TENANT, ref) == b"datos"
    assert storage.exists(TENANT, ref)
    # Una referencia con el depósito equivocado no desvía la lectura ni el borrado.
    wrong = _ref(DOCS if bucket == BIO else BIO, ref.key)
    assert storage.get(TENANT, wrong) == b"datos"
    storage.presign_put(TENANT, key)
    storage.presign_get(TENANT, wrong)
    assert {p["Bucket"] for p in s3.presigns} == {bucket}
    assert storage.delete_many(TENANT, [wrong]) == 1
    assert s3.delete_calls == [(bucket, 1)]


def test_without_biometrics_bucket_everything_goes_to_artifacts(s3: _FakeS3) -> None:
    storage = _storage(biometrics="")
    storage.put(TENANT, f"sessions/{SID}/SELFIE", b"datos")
    assert s3.puts[0]["Bucket"] == DOCS


def test_delete_prefix_removes_all_versions_and_markers_in_both_buckets(s3: _FakeS3) -> None:
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_FRONT", versions=3, marker=True)
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_BACK", versions=2)
    s3.add(BIO, f"tenants/acme/sessions/{SID}/SELFIE", versions=2, marker=True)
    s3.add(BIO, f"tenants/acme/sessions/{SID}/LIVENESS_REFERENCE-1", versions=1)
    s3.add(BIO, f"tenants/acme/sessions/{'b' * 32}/SELFIE")  # otra sesión: se conserva
    s3.add(DOCS, f"tenants/otro/sessions/{SID}/DOC_FRONT")  # otro inquilino: se conserva
    assert _storage().delete_prefix(TENANT, f"sessions/{SID}/") == 10
    assert [e[0] for e in s3.entries[DOCS]] == [f"tenants/otro/sessions/{SID}/DOC_FRONT"]
    assert [e[0] for e in s3.entries[BIO]] == [f"tenants/acme/sessions/{'b' * 32}/SELFIE"]


def test_delete_prefix_returns_the_number_of_versions_and_markers(s3: _FakeS3) -> None:
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_FRONT", versions=3, marker=True)
    s3.add(BIO, f"tenants/acme/sessions/{SID}/SELFIE", versions=2)
    assert _storage().delete_prefix(TENANT, f"sessions/{SID}/") == 6


def test_same_bucket_is_visited_once(s3: _FakeS3) -> None:
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/SELFIE", versions=2)
    assert _storage(biometrics=DOCS).delete_prefix(TENANT, f"sessions/{SID}/") == 2
    assert {b for b, _ in s3.delete_calls} == {DOCS}


def test_empty_prefix_only_deletes_that_tenant(s3: _FakeS3) -> None:
    s3.add(DOCS, "tenants/acme/sessions/x/DOC_FRONT")
    s3.add(DOCS, "tenants/acme2/sessions/x/DOC_FRONT")
    s3.add(DOCS, "tenants/otro/sessions/x/DOC_FRONT")
    s3.add(DOCS, "otra-raiz/objeto")
    for empty in ("", "/"):
        s3.add(DOCS, "tenants/acme/sessions/x/DOC_FRONT")
        assert _storage().delete_prefix(TENANT, empty) >= 1
    assert sorted(e[0] for e in s3.entries[DOCS]) == [
        "otra-raiz/objeto",
        "tenants/acme2/sessions/x/DOC_FRONT",
        "tenants/otro/sessions/x/DOC_FRONT",
    ]


@pytest.mark.parametrize(
    "prefix",
    ["..", "../otro/", "sessions/../../otro/", "a/./b", "sessions\\..\\otro", "tenants/acme/.."],
)
def test_dotdot_is_rejected_before_any_call(s3: _FakeS3, prefix: str) -> None:
    s3.add(DOCS, "tenants/otro/x")
    with pytest.raises(TenantIsolationError):
        _storage().delete_prefix(TENANT, prefix)
    assert s3.delete_calls == [] and len(s3.entries[DOCS]) == 1


def test_other_tenant_prefix_is_confined_under_own_root(s3: _FakeS3) -> None:
    s3.add(DOCS, "tenants/otro/sessions/x/DOC_FRONT")
    assert _storage().delete_prefix(TENANT, "tenants/otro/sessions/") == 0
    assert len(s3.entries[DOCS]) == 1


def test_batches_are_at_most_1000(s3: _FakeS3) -> None:
    s3.page_size = 2500
    for n in range(2300):
        s3.add(DOCS, f"tenants/acme/sessions/{SID}/k{n:05d}")
    assert _storage().delete_prefix(TENANT, "") == 2300
    sizes = [n for b, n in s3.delete_calls if b == DOCS]
    assert sizes == [1000, 1000, 300]


def test_partial_failure_raises_instead_of_returning_a_count(s3: _FakeS3) -> None:
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_FRONT", versions=2)
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_BACK")
    s3.fail_keys = {f"tenants/acme/sessions/{SID}/DOC_BACK"}
    with pytest.raises(OnboardingError) as info:
        _storage().delete_prefix(TENANT, f"sessions/{SID}/")
    assert info.value.details["failed"] == 1


@pytest.mark.parametrize(
    "key",
    [
        f"tenants/otro/sessions/{SID}/DOC_FRONT",
        f"tenants/acme/../otro/sessions/{SID}/DOC_FRONT",
        f"sessions/{SID}/DOC_FRONT",
    ],
)
def test_reads_by_key_never_leave_the_tenant(s3: _FakeS3, key: str) -> None:
    storage = _storage()
    s3.add(DOCS, key)
    foreign = _ref(DOCS, key)
    with pytest.raises(TenantIsolationError):
        storage.presign_get(TENANT, foreign)
    with pytest.raises(TenantIsolationError):
        storage.get(TENANT, foreign)
    assert storage.exists(TENANT, foreign) is False  # como el adaptador en memoria
    assert storage.delete_many(TENANT, [foreign]) == 0
    assert s3.presigns == [] and s3.delete_calls == []
    assert len(s3.entries[DOCS]) == 1


def test_delete_many_removes_every_version_of_exactly_the_requested_key(s3: _FakeS3) -> None:
    base = f"tenants/acme/sessions/{SID}"
    s3.add(BIO, f"{base}/SELFIE", versions=3, marker=True)
    s3.add(BIO, f"{base}/SELFIE-2", versions=2)  # empieza igual: no debe tocarse
    s3.add(BIO, f"{base}/SELFIE/hijo")
    s3.add(DOCS, f"{base}/DOC_FRONT", versions=2)
    refs = [_ref(BIO, f"{base}/SELFIE"), _ref(DOCS, f"{base}/DOC_FRONT")]
    assert _storage().delete_many(TENANT, refs) == 2
    assert sorted({e[0] for e in s3.entries[BIO]}) == [f"{base}/SELFIE-2", f"{base}/SELFIE/hijo"]
    assert len([e for e in s3.entries[BIO] if e[0] == f"{base}/SELFIE-2"]) == 2
    assert s3.entries[DOCS] == []


def test_delete_many_keeps_the_tenant_filter_and_reports_failures(s3: _FakeS3) -> None:
    base = f"tenants/acme/sessions/{SID}"
    s3.add(DOCS, f"tenants/otro/sessions/{SID}/DOC_FRONT", versions=2)
    s3.add(DOCS, f"{base}/DOC_BACK")
    s3.fail_keys = {f"{base}/DOC_BACK"}
    refs = [_ref(DOCS, f"tenants/otro/sessions/{SID}/DOC_FRONT"), _ref(DOCS, f"{base}/DOC_BACK")]
    assert _storage().delete_many(TENANT, refs) == 0
    assert len(s3.entries[DOCS]) == 3


def test_delete_prefix_treats_the_prefix_as_a_directory(s3: _FakeS3) -> None:
    for bucket in (DOCS, BIO):
        s3.add(bucket, "tenants/acme/a/b/uno")
        s3.add(bucket, "tenants/acme/a/bc/uno")
    assert _storage().delete_prefix(TENANT, "a/b") == 2
    for bucket in (DOCS, BIO):
        assert [e[0] for e in s3.entries[bucket]] == ["tenants/acme/a/bc/uno"]


def test_get_reads_an_object_up_to_the_limit_and_rejects_one_more_byte(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int | None] = []
    read = _Body.read

    def _spy(self: _Body, amt: int | None = None) -> bytes:
        asked.append(amt)
        return read(self, amt)

    monkeypatch.setattr(_Body, "read", _spy)
    s3.add(DOCS, f"tenants/acme/sessions/{SID}/DOC_FRONT")
    ref = _ref(DOCS, f"tenants/acme/sessions/{SID}/DOC_FRONT")
    size = len(b"datos")
    at_limit = S3ObjectStorage(Settings(artifact_bucket=DOCS, max_artifact_bytes=size))
    assert at_limit.get(TENANT, ref) == b"datos"
    over = S3ObjectStorage(Settings(artifact_bucket=DOCS, max_artifact_bytes=size - 1))
    with pytest.raises(ValidationError) as caught:
        over.get(TENANT, ref)
    assert caught.value.details["max_bytes"] == size - 1
    assert asked == [size + 1, size]


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


@pytest.mark.parametrize("operation", ["exists", "delete_many"])
def test_a_foreign_reference_is_discarded_and_signalled_once(
    s3: _FakeS3, log: io.StringIO, operation: str
) -> None:
    keys = ["tenants/otro/sessions/x/DOC_FRONT", "tenants/otro/sessions/x/DOC_BACK"]
    for key in keys:
        s3.add(DOCS, key)
    refs = [_ref(DOCS, key) for key in keys]
    if operation == "exists":
        assert _storage().exists(TENANT, refs[0]) is False
    else:
        assert _storage().delete_many(TENANT, refs) == 0

    (record,) = [json.loads(line) for line in log.getvalue().splitlines()]
    assert record["fields"]["event"] == "tenant_scope_mismatch"
    assert record["tenant_id"] == TENANT.value and "otro" not in log.getvalue()
    assert s3.delete_calls == []


_DOC_KEY = f"tenants/acme/sessions/{SID}/DOC_FRONT"


def _deny(monkeypatch: pytest.MonkeyPatch, s3: _FakeS3, code: str, *operations: str) -> None:
    def _fail(**kw: Any) -> Any:
        raise _S3Error(code)

    for operation in operations:
        monkeypatch.setattr(s3, operation, _fail)


@pytest.mark.parametrize(
    ("operation", "code"),
    [
        *(("exists", code) for code in ("403", "AccessDenied", "Forbidden", "SlowDown")),
        *(("get", code) for code in ("AccessDenied", "SlowDown", "NoSuchBucket")),
    ],
)
def test_a_read_failure_over_a_present_object_is_not_reported_as_missing(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch, operation: str, code: str
) -> None:
    s3.add(DOCS, _DOC_KEY)
    _deny(monkeypatch, s3, code, "head_object", "get_object")
    with pytest.raises(ProviderUnavailableError):
        getattr(_storage(), operation)(TENANT, _ref(DOCS, _DOC_KEY))


def test_a_missing_bucket_looks_like_a_missing_object_to_exists(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`HeadObject` no trae cuerpo de error: un depósito inexistente responde 404."""
    _deny(monkeypatch, s3, "404", "head_object")
    assert _storage().exists(TENANT, _ref(DOCS, _DOC_KEY)) is False


@pytest.mark.parametrize("operation", ["exists", "get"])
def test_the_sdk_text_never_reaches_the_error_or_the_log(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch, log: io.StringIO, operation: str
) -> None:
    error = _S3Error("AccessDenied")
    error.args = (f"arn:aws:s3:::{DOCS}/{_DOC_KEY} AccessDenied",)

    def _fail(**kw: Any) -> Any:
        raise error

    for name in ("head_object", "get_object", "list_objects_v2"):
        monkeypatch.setattr(s3, name, _fail)
    with pytest.raises(ProviderUnavailableError) as caught:
        getattr(_storage(), operation)(TENANT, _ref(DOCS, _DOC_KEY))

    shown = "".join(traceback.format_exception(caught.value)) + json.dumps(caught.value.to_dict())
    (record,) = [json.loads(line) for line in log.getvalue().splitlines()]
    assert record["fields"] == {"error_code": "AccessDenied"}
    for secret in (DOCS, _DOC_KEY, "arn:"):
        assert secret not in shown and secret not in log.getvalue()


@pytest.mark.parametrize("operation", ["exists", "get"])
def test_a_failure_creating_the_client_is_not_a_read_result(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    def _missing(service: str, region: str) -> Any:
        raise MissingDependencyError("boto3", "aws")

    monkeypatch.setattr(persistence, "client", _missing)
    with pytest.raises(MissingDependencyError):
        getattr(_storage(), operation)(TENANT, _ref(DOCS, _DOC_KEY))


@pytest.mark.parametrize("operation", ["exists", "get"])
def test_a_403_with_a_denied_listing_is_a_read_failure(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    _deny(monkeypatch, s3, "AccessDenied", "head_object", "get_object", "list_objects_v2")
    with pytest.raises(ProviderUnavailableError):
        getattr(_storage(), operation)(TENANT, _ref(DOCS, _DOC_KEY))


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NoSuchVersion", "NotFound", "403"])
@pytest.mark.parametrize("neighbour", [None, "-20"])
def test_an_absent_object_is_reported_as_missing(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch, code: str, neighbour: str | None
) -> None:
    """Con 403, una clave vecina que comparte prefijo no cuenta como el objeto pedido."""
    key = f"tenants/acme/sessions/{SID}/LIVENESS_REFERENCE-2"
    if neighbour:
        s3.add(BIO, f"tenants/acme/sessions/{SID}/LIVENESS_REFERENCE-20")
    _deny(monkeypatch, s3, code, "head_object", "get_object")
    assert _storage().exists(TENANT, _ref(BIO, key)) is False
    with pytest.raises(ObjectNotFoundError):
        _storage().get(TENANT, _ref(BIO, key))


@pytest.mark.parametrize("code", ["texto con espacios y datos", "A" * 5000])
def test_an_unexpected_error_code_is_not_logged(
    s3: _FakeS3, monkeypatch: pytest.MonkeyPatch, log: io.StringIO, code: str
) -> None:
    _deny(monkeypatch, s3, code, "get_object")
    with pytest.raises(ProviderUnavailableError):
        _storage().get(TENANT, _ref(DOCS, _DOC_KEY))
    (record,) = [json.loads(line) for line in log.getvalue().splitlines()]
    assert record["fields"] == {"error_code": "sin_codigo"}
    assert code not in log.getvalue()
