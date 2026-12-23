"""`RekognitionFaceMatch`: solo hay coincidencia con exactamente un rostro en cada imagen."""

from __future__ import annotations

from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import RekognitionFaceMatch
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    ProviderThrottledError,
    ProviderUnavailableError,
    TenantIsolationError,
)

TENANT = TenantId("acme")
SETTINGS = Settings(artifact_bucket="documentos", biometrics_bucket="biometria")


def _ref(key: str) -> ObjectRef:
    # El depósito declarado es a propósito erróneo: el adaptador debe resolverlo por la clave.
    return ObjectRef(uri=f"s3://otro/{key}", bucket="otro", key=key, sha256="0" * 64)


REFERENCE = _ref("tenants/acme/sessions/s/LIVENESS_REFERENCE-ab")
SELFIE = _ref("tenants/acme/sessions/s/SELFIE")


class _ServiceError(Exception):
    """Misma forma que `botocore.exceptions.ClientError`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _response(*similarities: float, unmatched: int = 0) -> dict[str, Any]:
    return {
        "FaceMatches": [
            {"Similarity": value, "Face": {"Quality": {"Sharpness": 80.0}}}
            for value in similarities
        ],
        "UnmatchedFaces": [{}] * unmatched,
    }


class _FakeRekognition:
    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def compare_faces(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _install(monkeypatch: pytest.MonkeyPatch, *outcomes: Any) -> _FakeRekognition:
    fake = _FakeRekognition(*outcomes)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    return fake


def test_match_checks_both_images_by_s3_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(97.0), _response(96.0))
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE, threshold=0.82)

    assert result.matched and result.similarity == pytest.approx(0.96)
    assert (result.quality_candidate, result.quality_reference) == (0.8, 0.8)
    source = {"S3Object": {"Bucket": "biometria", "Name": REFERENCE.key}}
    target = {"S3Object": {"Bucket": "biometria", "Name": SELFIE.key}}
    assert fake.calls == [
        {"SourceImage": source, "TargetImage": target, "SimilarityThreshold": 0},
        {"SourceImage": target, "TargetImage": source, "SimilarityThreshold": 0},
    ]


def test_document_photo_is_read_from_the_artifact_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(10.0))
    front = _ref("tenants/acme/sessions/s/DOC_FRONT")
    RekognitionFaceMatch(SETTINGS).compare(TENANT, front, SELFIE)
    assert fake.calls[0]["SourceImage"]["S3Object"]["Bucket"] == "documentos"


def test_low_similarity_is_reported_without_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(78.0))
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE, threshold=0.82)
    assert not result.matched and result.similarity == pytest.approx(0.78)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "outcome",
    [
        _ServiceError("InvalidParameterException"),  # sin rostro
        _response(),
        _response(unmatched=1),
        _response(99.0, unmatched=1),
        _response(99.0, 98.0),
    ],
)
def test_no_face_or_several_faces_never_match(
    monkeypatch: pytest.MonkeyPatch, outcome: Any
) -> None:
    _install(monkeypatch, outcome)
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE, threshold=0.82)
    assert not result.matched and result.similarity == 0.0


def test_several_faces_in_the_reference_never_match(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _response(99.0), _response(99.0, unmatched=1))
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE, threshold=0.82)
    assert not result.matched and result.similarity == 0.0


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (_ServiceError("InternalServerError"), ProviderUnavailableError),
        (_ServiceError("InvalidS3ObjectException"), ProviderUnavailableError),
        (RuntimeError("sin red"), ProviderUnavailableError),
        (_ServiceError("ThrottlingException"), ProviderThrottledError),
        (_ServiceError("ProvisionedThroughputExceededException"), ProviderThrottledError),
    ],
)
def test_service_errors(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: type[Exception]
) -> None:
    _install(monkeypatch, failure)
    with pytest.raises(expected):
        RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE)


def test_another_tenants_object_is_rejected_before_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    foreign = _ref("tenants/otro/sessions/s/SELFIE")
    with pytest.raises(TenantIsolationError):
        RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, foreign)
    assert fake.calls == []


def test_quality_of_a_single_face(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _response(100.0))
    assert RekognitionFaceMatch(SETTINGS).assess_quality(TENANT, SELFIE) == pytest.approx(0.8)
