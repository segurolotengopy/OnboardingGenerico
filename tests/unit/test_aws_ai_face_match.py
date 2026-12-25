"""`RekognitionFaceMatch`: todos los rostros del documento deben ser la persona viva."""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai, persistence
from onboarding_generico.adapters.aws.ai import RekognitionFaceMatch
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    ConfigurationError,
    IntegrityError,
    MissingDependencyError,
    ObjectNotFoundError,
    ProviderContractViolationError,
    ProviderThrottledError,
    ProviderUnavailableError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.ports.face_match import DocumentFace
from onboarding_generico.ports.ocr import BoundingBox

TENANT = TenantId("acme")
SETTINGS = Settings(artifact_bucket="documentos", biometrics_bucket="biometria")


def _ref(key: str) -> ObjectRef:
    # El depósito declarado es a propósito erróneo: el adaptador debe resolverlo por la clave.
    digest = hashlib.sha256(_content(key)).hexdigest()
    return ObjectRef(uri=f"s3://otro/{key}", bucket="otro", key=key, sha256=digest)


def _content(key: str) -> bytes:
    return f"contenido sintetico de {key}".encode()


REFERENCE = _ref("tenants/acme/sessions/s/LIVENESS_REFERENCE-ab")
SELFIE = _ref("tenants/acme/sessions/s/SELFIE")
FRONT = _ref("tenants/acme/sessions/s/DOC_FRONT")


class _ServiceError(Exception):
    """Misma forma que `botocore.exceptions.ClientError`."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


BOX = {"Left": 0.1, "Top": 0.2, "Width": 0.3, "Height": 0.4}


def _face(similarity: Any, sharpness: float = 80.0) -> dict[str, Any]:
    face = {"Quality": {"Sharpness": sharpness}, "BoundingBox": BOX}
    return {"Similarity": similarity, "Face": face}


def _response(*similarities: Any, unmatched: int = 0) -> dict[str, Any]:
    return {
        "FaceMatches": [_face(value) for value in similarities],
        "UnmatchedFaces": [{"BoundingBox": BOX}] * unmatched,
    }


class _FakeAws:
    """Hace de S3 y de Rekognition."""

    def __init__(self, *outcomes: Any) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []
        self.version: str | None = "v1"
        self.replaced: set[str] = set()
        self.reads: list[tuple[str, str, str]] = []

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        return {"VersionId": self.version} if self.version is not None else {}

    def get_object(self, *, Bucket: str, Key: str, VersionId: str) -> dict[str, Any]:  # noqa: N803
        self.reads.append((Bucket, Key, VersionId))
        data = b"otra imagen" if Key in self.replaced else _content(Key)
        return {"Body": io.BytesIO(data)}

    def compare_faces(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _install(monkeypatch: pytest.MonkeyPatch, *outcomes: Any) -> _FakeAws:
    fake = _FakeAws(*outcomes)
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
            "SourceImage": {
                "S3Object": {"Bucket": "biometria", "Name": REFERENCE.key, "Version": "v1"}
            },
            "TargetImage": {
                "S3Object": {"Bucket": "documentos", "Name": FRONT.key, "Version": "v1"}
            },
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
        {"FaceMatches": [None], "UnmatchedFaces": []},
        {"FaceMatches": [_face(99.0)]},
        {"UnmatchedFaces": []},
        {"FaceMatches": [{"Similarity": 99.0, "Face": {}}], "UnmatchedFaces": []},
        {"FaceMatches": [], "UnmatchedFaces": [{"BoundingBox": {**BOX, "Left": float("nan")}}]},
        {"FaceMatches": None},
        {"FaceMatches": [{"Similarity": 99.0, "Face": "x"}], "UnmatchedFaces": []},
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


def test_an_invalid_parameter_reports_no_faces_and_never_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, _ServiceError("InvalidParameterException"))
    result = _compare()
    assert result.matched is False and result.partial_match is False
    assert result.similarity == 0.0 and result.target_faces == ()


def test_another_tenants_object_is_rejected_before_calling(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(TenantIsolationError):
        _compare(candidate=_ref("tenants/otro/sessions/s/DOC_FRONT"))
    assert fake.calls == []


def test_quality_of_a_single_face(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _response(100.0))
    assert RekognitionFaceMatch(SETTINGS).assess_quality(TENANT, SELFIE) == pytest.approx(0.8)


def test_the_compared_version_is_the_verified_one(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(99.0))
    _compare()
    assert fake.reads == [("biometria", REFERENCE.key, "v1"), ("documentos", FRONT.key, "v1")]


@pytest.mark.parametrize("replaced", [REFERENCE.key, FRONT.key])
def test_a_replaced_image_is_never_compared(monkeypatch: pytest.MonkeyPatch, replaced: str) -> None:
    fake = _install(monkeypatch)
    fake.replaced.add(replaced)
    with pytest.raises(IntegrityError):
        _compare()
    assert fake.calls == []


@pytest.mark.parametrize("version", [None, "null"])
def test_without_a_version_nothing_is_compared(
    monkeypatch: pytest.MonkeyPatch, version: str | None
) -> None:
    fake = _install(monkeypatch)
    fake.version = version
    with pytest.raises(IntegrityError):
        _compare()
    assert fake.calls == []


def _refuse(code: str) -> Any:
    def _fail(**kwargs: Any) -> Any:
        raise _ServiceError(code)

    return _fail


def test_a_missing_object_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch)
    monkeypatch.setattr(fake, "head_object", _refuse("404"))
    with pytest.raises(ObjectNotFoundError):
        _compare()


def test_a_denied_read_of_a_present_object_is_a_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install(monkeypatch)
    # La confirmación del 403 pide su cliente desde el módulo de persistencia.
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    monkeypatch.setattr(fake, "head_object", _refuse("AccessDenied"))
    monkeypatch.setattr(
        fake,
        "list_objects_v2",
        lambda **kwargs: {"Contents": [{"Key": kwargs["Prefix"]}]},
        raising=False,
    )
    with pytest.raises(ProviderUnavailableError) as caught:
        _compare()
    assert caught.value.__suppress_context__ is True
    assert fake.calls == []


def test_a_missing_sdk_is_not_reported_as_a_missing_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(service: str, region: str) -> Any:
        raise MissingDependencyError("boto3", "aws")

    monkeypatch.setattr(ai, "client", missing)
    with pytest.raises(MissingDependencyError):
        _compare()


@pytest.mark.parametrize(
    "key",
    [
        "tenants/acme/sessions/OTHER/DOC_FRONT",
        "tenants/acme/DOC_FRONT",
        "tenants/acme/x/s/DOC_FRONT",
    ],
)
def test_both_images_must_belong_to_the_same_session(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    fake = _install(monkeypatch)
    with pytest.raises(ValidationError):
        _compare(candidate=_ref(key))
    assert fake.calls == [] and fake.reads == []


def test_the_boxes_of_the_document_faces_are_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _response(99.0, unmatched=1))
    result = _compare()
    box = BoundingBox(left=0.1, top=0.2, width=0.3, height=0.4)
    assert result.target_faces == (DocumentFace(box, 0.99), DocumentFace(box, None))
    assert "target_faces" not in result.audit_summary()


def test_an_object_over_the_limit_is_not_read_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install(monkeypatch, _response(97.0))
    size = max(len(_content(REFERENCE.key)), len(_content(FRONT.key)))
    settings = replace(SETTINGS, max_artifact_bytes=size - 1)
    with pytest.raises(ValidationError):
        RekognitionFaceMatch(settings).compare(TENANT, REFERENCE, FRONT, threshold=0.82)
    assert fake.calls == []


@pytest.mark.parametrize("error", [OSError("conexión cortada"), TimeoutError()])
def test_a_network_error_while_reading_is_retryable(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    class _Cut:
        def read(self, amt: int) -> bytes:
            raise error

    fake = _install(monkeypatch, _response(97.0))
    monkeypatch.setattr(fake, "get_object", lambda **kwargs: {"Body": _Cut()})
    with pytest.raises(ProviderUnavailableError) as caught:
        _compare()
    assert caught.value.retryable and fake.calls == []
