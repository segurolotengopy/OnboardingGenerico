"""`RekognitionFaceMatch`: nunca hay coincidencia sin una devuelta por el servicio."""

from __future__ import annotations

from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import RekognitionFaceMatch
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    ConfigurationError,
    ProviderContractViolationError,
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
FRONT = _ref("tenants/acme/sessions/s/DOC_FRONT")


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


@pytest.mark.parametrize("pair", [(REFERENCE, FRONT), (FRONT, REFERENCE)])
def test_the_document_is_compared_in_one_call_as_the_source(
    monkeypatch: pytest.MonkeyPatch, pair: tuple[ObjectRef, ObjectRef]
) -> None:
    # Como origen, el servicio toma el rostro mayor: el retrato fantasma no decide.
    fake = _install(monkeypatch, _response(97.0))
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, *pair)
    assert result.matched and result.similarity == pytest.approx(0.97)
    assert fake.calls == [
        {
            "SourceImage": {"S3Object": {"Bucket": "documentos", "Name": FRONT.key}},
            "TargetImage": {"S3Object": {"Bucket": "biometria", "Name": REFERENCE.key}},
            "SimilarityThreshold": 0,
        }
    ]
    qualities = (result.quality_reference, result.quality_candidate)
    assert qualities == ((0.8, 0.0) if pair[1] is FRONT else (0.0, 0.8))


@pytest.mark.parametrize(
    "response",
    [_response(), _response(unmatched=1), _response(99.0, unmatched=1), _response(99.0, 98.0)],
)
def test_the_liveness_photo_needs_exactly_one_face(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]
) -> None:
    _install(monkeypatch, response)
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, FRONT)
    assert not result.matched and result.similarity == 0.0


@pytest.mark.parametrize("threshold", [0.0, -0.1, 1.01, 82.0, float("nan"), float("inf")])
def test_an_invalid_threshold_fails_before_calling(
    monkeypatch: pytest.MonkeyPatch, threshold: float
) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(ConfigurationError):
        RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, FRONT, threshold=threshold)
    assert fake.calls == []


@pytest.mark.parametrize(
    "similarity", [float("nan"), float("inf"), float("-inf"), None, "99", True, -1.0, 100.5]
)
@pytest.mark.parametrize("target", [FRONT, SELFIE])
def test_an_invalid_similarity_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, similarity: Any, target: ObjectRef
) -> None:
    _install(monkeypatch, _response(similarity))
    with pytest.raises(ProviderContractViolationError):
        RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, target)


def test_low_similarity_is_reported_without_matching(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(78.0))
    result = RekognitionFaceMatch(SETTINGS).compare(TENANT, REFERENCE, SELFIE, threshold=0.82)
    assert not result.matched and result.similarity == pytest.approx(0.78)
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "outcome",
    [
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
        (_ServiceError("InvalidParameterException"), ProviderUnavailableError),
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
