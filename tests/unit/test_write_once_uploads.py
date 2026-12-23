"""Las cargas del cliente son de una sola escritura en los tres almacenes."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from onboarding_generico.adapters.aws import _client, persistence
from onboarding_generico.adapters.gcp import persistence as gcp
from onboarding_generico.adapters.inmemory.storage import InMemoryObjectStorage
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import AuthorizationError, ConcurrencyError

TENANT = TenantId("acme")


def test_aws_signs_the_single_write_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    arn = "arn:aws:kms:us-east-1:111122223333:key/k"

    def presign(method: str, **kwargs: Any) -> str:
        seen.update(kwargs["Params"])
        return "https://firmada"

    fake = SimpleNamespace(generate_presigned_url=presign)
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    storage = persistence.S3ObjectStorage(Settings(storage_kms_key_arn=arn))
    upload = storage.presign_put(TENANT, "sessions/s/DOC_FRONT", content_type="image/jpeg")
    assert seen["IfNoneMatch"] == "*"
    assert upload.required_headers == {
        "Content-Type": "image/jpeg",
        "If-None-Match": "*",
        "x-amz-server-side-encryption": "aws:kms",
        "x-amz-server-side-encryption-aws-kms-key-id": arn,
    }


def test_the_s3_client_signs_with_sigv4(monkeypatch: pytest.MonkeyPatch) -> None:
    """Con la firma antigua, `If-None-Match` desaparece de la URL sin error."""
    built: list[dict[str, Any]] = []
    config = ModuleType("botocore.config")
    config.Config = dict  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "botocore", ModuleType("botocore"))
    monkeypatch.setitem(sys.modules, "botocore.config", config)
    boto3 = SimpleNamespace(client=lambda service, **kw: built.append(kw))
    monkeypatch.setattr(_client, "require_boto3", lambda: boto3)
    _client.client.cache_clear()
    try:
        _client.client("s3", "us-east-1")
        _client.client("kms", "us-east-1")
    finally:
        _client.client.cache_clear()
    assert built[0]["config"] == {"signature_version": "s3v4"}
    assert "config" not in built[1]


def test_gcp_signs_the_single_write_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def sign(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "https://firmada"

    blob = SimpleNamespace(generate_signed_url=sign)
    monkeypatch.setattr(gcp, "signing_access_token", lambda: "token-de-prueba")
    store = gcp.GcsObjectStorage(Settings(signer_service_account="firma@example.invalid"))
    monkeypatch.setattr(
        type(store), "_bucket", lambda self, name: SimpleNamespace(blob=lambda key: blob)
    )
    upload = store.presign_put(TENANT, "sessions/s/DOC_FRONT", content_type="image/jpeg")
    assert seen["headers"] == {"x-goog-if-generation-match": "0"}
    assert upload.required_headers == {
        "Content-Type": "image/jpeg",
        "x-goog-if-generation-match": "0",
    }


def test_a_second_client_upload_to_the_same_key_is_rejected() -> None:
    storage = InMemoryObjectStorage()
    url = storage.presign_put(TENANT, "sessions/s/DOC_FRONT").url
    storage.upload_presigned(url, b"primera")
    for again in (url, storage.presign_put(TENANT, "sessions/s/DOC_FRONT").url):
        with pytest.raises(ConcurrencyError):
            storage.upload_presigned(again, b"segunda")
    # Recaptura con clave nueva.
    fresh = storage.presign_put(TENANT, "sessions/s/DOC_FRONT_2").url
    storage.upload_presigned(fresh, b"otra")
    assert storage.object_count(TENANT) == 2
    # Las escrituras del servidor no cambian.
    ref = storage.put(TENANT, "sessions/s/DOC_FRONT", b"servidor")
    assert storage.get(TENANT, ref) == b"servidor"


def test_an_invalid_or_read_url_cannot_upload() -> None:
    storage = InMemoryObjectStorage()
    ref = storage.put(TENANT, "sessions/s/X", b"x")
    for url in ("mem://b/k?token=falso&op=put", storage.presign_get(TENANT, ref)):
        with pytest.raises(AuthorizationError):
            storage.upload_presigned(url, b"y")
