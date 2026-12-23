"""`RekognitionFaceMatch`: todos los rostros del documento deben ser la persona viva."""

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
    ValidationError,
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


def _face(similarity: Any, sharpness: float = 80.0) -> dict[str, Any]:
    return {"Similarity": similarity, "Face": {"Quality": {"Sharpness": sharpness}}}


def _response(*similarities: Any, unmatched: int = 0) -> dict[str, Any]:
    return {
        "FaceMatches": [_face(value) for value in similarities],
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


def _compare(
    reference: ObjectRef = REFERENCE, candidate: ObjectRef = FRONT, threshold: float = 0.82
) -> Any:
    return RekognitionFaceMatch(SETTINGS).compare(TENANT, reference, candidate, threshold=threshold)


@pytest.mark.parametrize("pair", [(REFERENCE, FRONT), (FRONT, REFERENCE)])
def test_one_call_with_the_liveness_photo_as_source(
    monkeypatch: pytest.MonkeyPatch, pair: tuple[ObjectRef, ObjectRef]
) -> None:
    fake = _install(monkeypatch, _response(97.0, 91.0))
    result = _compare(*pair)
    assert result.matched and not result.partial_match
    assert result.similarity == pytest.approx(0.91)  # la menor entre los rostros
    assert fake.calls == [
        {
            "SourceImage": {"S3Object": {"Bucket": "biometria", "Name": REFERENCE.key}},
            "TargetImage": {"S3Object": {"Bucket": "documentos", "Name": FRONT.key}},
            "SimilarityThreshold": 0,
        }
    ]
    qualities = (result.quality_reference, result.quality_candidate)
    assert qualities == ((0.0, 0.8) if pair[1] is FRONT else (0.8, 0.0))


@pytest.mark.parametrize(
    ("response", "similarity"),
    [(_response(99.0, 3.0), 0.03), (_response(99.0, unmatched=1), 0.0)],
)
def test_own_face_next_to_someone_elses_document_does_not_match(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any], similarity: float
) -> None:
    _install(monkeypatch, response)
    result = _compare()
    assert not result.matched and result.partial_match
    assert result.similarity == pytest.approx(similarity)
    assert result.audit_summary()["partial_match"] is True


@pytest.mark.parametrize("response", [_response(), _response(unmatched=2), _response(40.0, 3.0)])
def test_without_any_matching_face_there_is_no_partial_match(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]
) -> None:
    _install(monkeypatch, response)
    result = _compare()
    assert not result.matched and not result.partial_match


DOC_BACK = _ref("tenants/acme/sessions/s/DOC_BACK")
OTHER_FRONT = _ref("tenants/acme/sessions/t/DOC_FRONT")


@pytest.mark.parametrize(
    ("reference", "candidate"),
    [
        (FRONT, OTHER_FRONT),
        (FRONT, FRONT),
        (REFERENCE, REFERENCE),
        (SELFIE, SELFIE),
        (REFERENCE, SELFIE),
        (FRONT, SELFIE),
        (REFERENCE, DOC_BACK),
    ],
)
def test_other_pairs_are_rejected_before_calling(
    monkeypatch: pytest.MonkeyPatch, reference: ObjectRef, candidate: ObjectRef
) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(ValidationError):
        _compare(reference, candidate)
    assert fake.calls == []


@pytest.mark.parametrize("threshold", [0.0, -0.1, 1.01, 82.0, float("nan"), float("inf")])
def test_an_invalid_threshold_fails_before_calling(
    monkeypatch: pytest.MonkeyPatch, threshold: float
) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(ConfigurationError):
        _compare(threshold=threshold)
    assert fake.calls == []


@pytest.mark.parametrize(
    "response",
    [
        *(
            _response(99.0, value)
            for value in (float("nan"), float("inf"), float("-inf"), None, "99", True, -1.0, 100.5)
        ),
        {"FaceMatches": [None]},
        {"FaceMatches": None},
        {"FaceMatches": [{"Similarity": 99.0, "Face": "x"}]},
        {"FaceMatches": [_face(99.0)], "UnmatchedFaces": [None]},
        None,
    ],
)
def test_a_malformed_response_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, response: Any
) -> None:
    _install(monkeypatch, response)
    with pytest.raises(ProviderContractViolationError):
        _compare()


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
        _compare()


def test_another_tenants_object_is_rejected_before_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(TenantIsolationError):
        _compare(candidate=_ref("tenants/otro/sessions/s/DOC_FRONT"))
    assert fake.calls == []


def test_quality_of_a_single_face(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _response(100.0))
    assert RekognitionFaceMatch(SETTINGS).assess_quality(TENANT, SELFIE) == pytest.approx(0.8)
