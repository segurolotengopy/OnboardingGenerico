"""`S3ObjectStorage` cifra con el ARN de la clave: la política del bucket compara el ARN."""

from __future__ import annotations

from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import S3ObjectStorage
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import ConfigurationError

KMS_ARN = "arn:aws:kms:us-east-1:111122223333:key/11111111-2222-3333-4444-555555555555"
TENANT = TenantId("acme")


class _FakeS3:
    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.presigns: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.puts.append(kwargs)
        return {}

    def generate_presigned_url(self, method: str, **kwargs: Any) -> str:
        self.presigns.append(kwargs["Params"])
        return "https://example.invalid/url"


@pytest.fixture()
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> _FakeS3:
    fake = _FakeS3()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    return fake


def test_put_and_presign_use_the_key_arn(fake_s3: _FakeS3) -> None:
    storage = S3ObjectStorage(Settings(storage_kms_key_arn=KMS_ARN))
    storage.put(TENANT, "sessions/s/X", b"datos")
    storage.presign_put(TENANT, "sessions/s/X")
    assert fake_s3.puts[0]["SSEKMSKeyId"] == KMS_ARN
    assert fake_s3.presigns[0]["SSEKMSKeyId"] == KMS_ARN


@pytest.mark.parametrize("arn", ["", "alias/og-dev-tenant"])
def test_without_a_key_arn_nothing_is_written(fake_s3: _FakeS3, arn: str) -> None:
    storage = S3ObjectStorage(Settings(storage_kms_key_arn=arn))
    with pytest.raises(ConfigurationError):
        storage.put(TENANT, "sessions/s/X", b"datos")
    with pytest.raises(ConfigurationError):
        storage.presign_put(TENANT, "sessions/s/X")
    assert fake_s3.puts == [] and fake_s3.presigns == []
