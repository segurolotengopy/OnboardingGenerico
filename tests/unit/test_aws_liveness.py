"""Pruebas de `RekognitionLiveness` con un cliente falso, sin `boto3` ni red."""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import (
    REKOGNITION_DECLARED_PAD_LEVEL,
    REKOGNITION_SESSION_TTL_SECONDS,
    RekognitionLiveness,
)
from onboarding_generico.adapters.inmemory import InMemoryObjectStorage
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConfigurationError, ProviderContractViolationError

KMS_ARN = "arn:aws:kms:us-east-1:111122223333:key/11111111-2222-3333-4444-555555555555"
SESSION = SessionId("a" * 32)
TENANT = TenantId("acme")
JPEG = b"\xff\xd8\xff\xe0" + b"CARA-DE-PRUEBA" * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"CARA-DE-PRUEBA" * 4
CHALLENGE = {"Type": "FaceMovementAndLightChallenge", "Version": "1.0.0"}

#: Patrón y longitud que AWS exige a `ClientRequestToken`.
_TOKEN_PATTERN = re.compile(r"^[a-zA-Z0-9\-_]{1,64}$")


class _FakeRekognition:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.result: dict[str, Any] = {}

    def create_face_liveness_session(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        return {"SessionId": f"sess-{len(self.calls)}"}

    def get_face_liveness_session_results(self, **kwargs: Any) -> dict[str, Any]:
        assert set(kwargs) == {"SessionId"}
        return self.result


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeRekognition:
    fake_client = _FakeRekognition()
    monkeypatch.setattr(ai, "client", lambda service, region: fake_client)
    return fake_client


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {"storage_kms_key_arn": KMS_ARN}
    values.update(overrides)
    return Settings(**values)


def _adapter(
    storage: InMemoryObjectStorage | None = None, **overrides: Any
) -> tuple[RekognitionLiveness, InMemoryObjectStorage]:
    store = storage or InMemoryObjectStorage()
    return RekognitionLiveness(_settings(**overrides), store), store


def _ok(**overrides: Any) -> dict[str, Any]:
    response: dict[str, Any] = {
        "Status": "SUCCEEDED",
        "Confidence": 97.5,
        "Challenge": dict(CHALLENGE),
        "ReferenceImage": {"Bytes": JPEG},
    }
    response.update(overrides)
    return response


def test_each_call_uses_a_distinct_valid_client_request_token(fake: _FakeRekognition) -> None:
    adapter = _adapter()[0]
    tenant = TenantId("acme")
    adapter.create_session(tenant)
    adapter.create_session(tenant)
    tokens = [call["ClientRequestToken"] for call in fake.calls]
    assert tokens[0] != tokens[1]
    assert all(_TOKEN_PATTERN.fullmatch(token) for token in tokens)


@pytest.mark.parametrize(("requested", "expected"), [(300, 180), (60, 60), (180, 180)])
def test_reported_validity_never_exceeds_the_aws_session_lifetime(
    fake: _FakeRekognition, requested: int, expected: int
) -> None:
    session = _adapter()[0].create_session(TenantId("acme"), ttl_seconds=requested)
    assert session.expires_in_seconds == expected
    assert session.expires_in_seconds <= REKOGNITION_SESSION_TTL_SECONDS


def test_create_session_sends_exact_parameters(fake: _FakeRekognition) -> None:
    _adapter()[0].create_session(TENANT)
    call = fake.calls[0]
    assert set(call) == {"KmsKeyId", "Settings", "ClientRequestToken"}
    assert call["KmsKeyId"] == KMS_ARN
    assert call["Settings"] == {
        "AuditImagesLimit": 0,
        "ChallengePreferences": [{"Type": "FaceMovementAndLightChallenge"}],
    }
    assert "OutputConfig" not in call["Settings"]


@pytest.mark.parametrize("arn", ["", "alias/og-dev-tenant", "key/1234"])
def test_constructor_requires_a_kms_key_arn(arn: str) -> None:
    with pytest.raises(ConfigurationError):
        RekognitionLiveness(_settings(storage_kms_key_arn=arn), InMemoryObjectStorage())


def test_verified_reference_photo_is_stored_under_tenant_and_session(
    fake: _FakeRekognition,
) -> None:
    adapter, store = _adapter()
    fake.result = _ok()
    result = adapter.get_result(TENANT, "sess-1", session_id=SESSION, threshold=0.90)
    assert result.passed is True
    ref = result.audited_image
    assert ref is not None
    # Mismo prefijo que la selfie: `tenants/{inquilino}/sessions/{sesión}/...`.
    assert re.fullmatch(
        rf"tenants/acme/sessions/{SESSION.value}/LIVENESS_REFERENCE-[0-9a-f]{{16}}", ref.key
    )
    assert ref.sha256 == hashlib.sha256(JPEG).hexdigest()
    assert ref.content_type == "image/jpeg"
    assert store.get(TENANT, ref) == JPEG


def test_content_type_follows_magic_bytes(fake: _FakeRekognition) -> None:
    adapter, _ = _adapter()
    fake.result = _ok(ReferenceImage={"Bytes": PNG})
    png = adapter.get_result(TENANT, "s", session_id=SESSION).audited_image
    fake.result = _ok(ReferenceImage={"Bytes": b"GIF89a-no-admitido"})
    other = adapter.get_result(TENANT, "s", session_id=SESSION).audited_image
    assert png is not None and png.content_type == "image/png"
    assert other is not None and other.content_type == "application/octet-stream"


def test_result_reports_what_the_provider_did_and_did_not_say(fake: _FakeRekognition) -> None:
    fake.result = _ok()
    result = _adapter()[0].get_result(TENANT, "s", session_id=SESSION)
    assert result.injection_reported is False
    assert result.injection_detected is False
    assert result.provider_status == "SUCCEEDED"
    assert result.challenge == "FaceMovementAndLightChallenge@1.0.0"
    assert (
        result.pad_level == REKOGNITION_DECLARED_PAD_LEVEL == "aws-declared:iBeta-PAD-L2@2023-10-19"
    )
    summary = result.audit_summary()
    assert summary["injection_reported"] is False
    assert summary["provider_status"] == "SUCCEEDED"
    assert summary["challenge"] == "FaceMovementAndLightChallenge@1.0.0"


def test_missing_reference_image_fails_and_writes_nothing(fake: _FakeRekognition) -> None:
    adapter, store = _adapter()
    for reference in ({}, {"Bytes": b""}, {"S3Object": {"Bucket": "b", "Name": "n"}}):
        fake.result = _ok(ReferenceImage=reference)
        result = adapter.get_result(TENANT, "s", session_id=SESSION)
        assert result.passed is False and result.audited_image is None
    fake.result = {k: v for k, v in _ok().items() if k != "ReferenceImage"}
    assert adapter.get_result(TENANT, "s", session_id=SESSION).passed is False
    assert store.object_count() == 0


@pytest.mark.parametrize("status", ["FAILED", "EXPIRED", "CREATED", "IN_PROGRESS"])
def test_any_status_other_than_succeeded_fails_even_with_bytes(
    fake: _FakeRekognition, status: str
) -> None:
    adapter, store = _adapter()
    fake.result = _ok(Status=status)
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    assert result.passed is False
    assert result.audited_image is None
    assert result.provider_status == status
    assert store.object_count() == 0


def test_score_just_below_the_threshold_fails(fake: _FakeRekognition) -> None:
    adapter, store = _adapter()
    fake.result = _ok(Confidence=89.9)
    result = adapter.get_result(TENANT, "s", session_id=SESSION, threshold=0.90)
    assert result.passed is False and result.audited_image is None
    assert store.object_count() == 0
    fake.result = _ok(Confidence=90.0)
    assert adapter.get_result(TENANT, "s", session_id=SESSION, threshold=0.90).passed is True


@pytest.mark.parametrize(
    "challenge",
    [{"Type": "FaceMovementChallenge", "Version": "1.0.0"}, {}, None],
)
def test_challenge_without_lights_fails(fake: _FakeRekognition, challenge: Any) -> None:
    adapter, store = _adapter()
    fake.result = _ok(Challenge=challenge)
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    assert result.passed is False and result.audited_image is None
    assert store.object_count() == 0


def test_oversized_reference_image_is_a_contract_violation(fake: _FakeRekognition) -> None:
    adapter, store = _adapter(max_artifact_bytes=1_000)
    fake.result = _ok(ReferenceImage={"Bytes": JPEG + b"\x00" * 1_000})
    with pytest.raises(ProviderContractViolationError):
        adapter.get_result(TENANT, "s", session_id=SESSION)
    assert store.object_count() == 0


def test_no_image_bytes_in_logs_or_audit(
    fake: _FakeRekognition, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _ = _adapter(max_artifact_bytes=1_000)
    marker = b"MARCA-BIOMETRICA-UNICA"
    caplog.set_level(logging.DEBUG)
    fake.result = _ok(ReferenceImage={"Bytes": JPEG[:4] + marker})
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    fake.result = _ok(ReferenceImage={"Bytes": JPEG[:4] + marker + b"\x00" * 2_000})
    with pytest.raises(ProviderContractViolationError) as excinfo:
        adapter.get_result(TENANT, "s", session_id=SESSION)
    visible = (
        caplog.text
        + repr(result.audit_summary())
        + str(excinfo.value)
        + repr(excinfo.value.details)
    )
    assert marker.decode() not in visible
    assert "ReferenceImage" not in visible


def test_each_liveness_check_stores_its_photo_under_its_own_key(fake: _FakeRekognition) -> None:
    """Dos intentos de la misma sesión no se pisan, y la clave no expone el identificador."""
    adapter, _ = _adapter()
    fake.result = _ok()
    first = adapter.get_result(TENANT, "sess-1", session_id=SESSION).audited_image
    second = adapter.get_result(TENANT, "sess-2", session_id=SESSION).audited_image
    assert first is not None and second is not None
    assert first.key != second.key
    assert "sess-1" not in first.key


@pytest.mark.parametrize("status", ["CREATED", "IN_PROGRESS", "EXPIRED"])
def test_unevaluated_statuses_allow_a_retry(fake: _FakeRekognition, status: str) -> None:
    adapter, _ = _adapter()
    fake.result = _ok(Status=status)
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    assert result.passed is False and result.retry_allowed is True
    assert result.audit_summary()["retry_allowed"] is True


@pytest.mark.parametrize("reference", [{}, {"Bytes": b""}])
def test_success_without_a_photo_allows_a_retry(fake: _FakeRekognition, reference: Any) -> None:
    adapter, store = _adapter()
    fake.result = _ok(ReferenceImage=reference)
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    assert result.passed is False and result.retry_allowed is True
    assert store.object_count() == 0


def test_a_passed_check_never_allows_a_retry(fake: _FakeRekognition) -> None:
    adapter, _ = _adapter()
    fake.result = _ok()
    result = adapter.get_result(TENANT, "s", session_id=SESSION)
    assert result.passed is True and result.retry_allowed is False


def test_failed_status_does_not_allow_a_retry(fake: _FakeRekognition) -> None:
    adapter, _ = _adapter()
    fake.result = _ok(Status="FAILED")
    assert adapter.get_result(TENANT, "s", session_id=SESSION).retry_allowed is False


def test_low_score_does_not_allow_a_retry(fake: _FakeRekognition) -> None:
    adapter, _ = _adapter()
    fake.result = _ok(Confidence=89.9)
    assert adapter.get_result(TENANT, "s", session_id=SESSION).retry_allowed is False


def test_a_different_challenge_does_not_allow_a_retry(fake: _FakeRekognition) -> None:
    adapter, _ = _adapter()
    fake.result = _ok(Challenge={"Type": "FaceMovementChallenge", "Version": "1.0.0"})
    assert adapter.get_result(TENANT, "s", session_id=SESSION).retry_allowed is False
