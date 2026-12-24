"""`OpenCvAlignment` mide la calidad y devuelve la misma imagen, sin enderezar."""

from __future__ import annotations

from typing import Any

import pytest
from image_headers import jpeg_bytes, png_bytes

from onboarding_generico.adapters.providers import cv_providers
from onboarding_generico.adapters.providers.cv_providers import OpenCvAlignment, TesseractOcr
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import MissingDependencyError, ValidationError

TENANT = TenantId("acme")
KEY = "tenants/acme/sessions/s/DOC_FRONT"
REF = ObjectRef(uri=f"s3://b/{KEY}", bucket="b", key=KEY, sha256="0" * 64)


class _Grey:
    size = 1000

    def __gt__(self, limit: int) -> Any:
        assert limit == 245
        return type("_Mask", (), {"sum": lambda self: 100})()


class _Image:
    shape = (1200, 1900, 3)


class _Cv2:
    """Solo lo que se usa: cualquier intento de detectar contornos fallaría."""

    IMREAD_GRAYSCALE = 0
    IMREAD_COLOR = 1
    IMREAD_IGNORE_ORIENTATION = 128
    COLOR_BGR2GRAY = 6
    CV_16S = 3

    def __init__(self, image: Any) -> None:
        self.image = image
        self.flags: list[int] = []
        self.converted = 0

    def imdecode(self, buffer: Any, flags: int) -> Any:
        self.flags.append(flags)
        return self.image

    def cvtColor(self, image: Any, code: int) -> _Grey:  # noqa: N802 - nombre de OpenCV
        self.converted += 1
        return _Grey()

    def Laplacian(self, grey: Any, depth: int) -> str:  # noqa: N802 - nombre de OpenCV
        assert depth == self.CV_16S
        return "laplaciano"

    def meanStdDev(self, image: str) -> tuple[None, list[list[float]]]:  # noqa: N802
        return None, [[20.0]]  # varianza 400


class _Numpy:
    uint8 = "uint8"

    def frombuffer(self, raw: bytes, dtype: str) -> bytes:
        return raw


class _Storage:
    def __init__(self, data: bytes | None = None) -> None:
        self.data = jpeg_bytes(1900, 1200) if data is None else data

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        return self.data


def _install(monkeypatch: pytest.MonkeyPatch, image: Any) -> _Cv2:
    cv2 = _Cv2(image)
    modules = {"cv2": cv2, "numpy": _Numpy()}
    monkeypatch.setattr(cv_providers, "_require", lambda name, package: modules[name])
    return cv2


def test_measures_quality_and_returns_the_same_image(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Image())
    result = OpenCvAlignment(_Storage()).align(TENANT, REF)
    assert result.aligned == REF and result.detected
    assert (result.sharpness, result.glare, result.resolution_px) == (0.8, 0.1, 1200)
    assert result.meets(min_sharpness=0.55, max_glare=0.30, min_resolution_px=1000)


def test_an_unreadable_image_is_not_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, None)
    result = OpenCvAlignment(_Storage()).align(TENANT, REF)
    assert result.aligned == REF and not result.detected


def test_without_storage_the_image_cannot_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _Image())
    with pytest.raises(MissingDependencyError):
        OpenCvAlignment().align(TENANT, REF)


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(4000, 3000),  # 12 MP
        jpeg_bytes(8000, 6000),  # 48 MP
        jpeg_bytes(8160, 6120),  # 50 MP
        jpeg_bytes(8160, 6120, progressive=True),
        jpeg_bytes(8160, 6120, progressive=True, sampling=(0x11,) * 3),
        png_bytes(8160, 6120),
    ],
    ids=["12mp", "48mp", "50mp", "50mp-progressive", "50mp-progressive-444", "50mp-png"],
)
def test_a_phone_photo_is_measured_in_colour_at_full_size(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    cv2 = _install(monkeypatch, _Image())
    assert OpenCvAlignment(_Storage(data)).align(TENANT, REF).detected
    assert cv2.flags == [cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION]
    assert cv2.converted == 1


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(12001, 10000),
        jpeg_bytes(12000, 8000),  # 96 MP: no entra en color a tamaño completo
        png_bytes(12000, 10000),
        png_bytes(65535, 65535),
        jpeg_bytes(12000, 10000, progressive=True, sampling=(0x11, 0x11, 0x11)),
        jpeg_bytes(12000, 10000, progressive=True, sampling=(0x11,) * 4),
        png_bytes(100, 100, animated=True),
    ],
    ids=[
        "over-120mp",
        "96mp",
        "120mp-png",
        "absurd",
        "progressive-444",
        "progressive-cmyk",
        "animated",
    ],
)
def test_an_image_that_needs_too_much_memory_is_not_decoded(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    cv2 = _install(monkeypatch, _Image())
    with pytest.raises(ValidationError):
        OpenCvAlignment(_Storage(data)).align(TENANT, REF)
    assert cv2.flags == []


@pytest.mark.parametrize("data", [b"imagen", b"RIFF0000WEBP", b"\xff\xd8\xff" + bytes(100)])
def test_without_a_readable_header_nothing_is_decoded(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    cv2 = _install(monkeypatch, _Image())
    assert not OpenCvAlignment(_Storage(data)).align(TENANT, REF).detected
    assert cv2.flags == []


@pytest.mark.parametrize(("variance", "meets"), [(275.0, True), (274.9, False)])
def test_the_sharpness_threshold_is_the_exact_variance(
    monkeypatch: pytest.MonkeyPatch, variance: float, meets: bool
) -> None:
    cv2 = _install(monkeypatch, _Image())
    monkeypatch.setattr(cv2, "meanStdDev", lambda image: (None, [[variance**0.5]]))
    result = OpenCvAlignment(_Storage()).align(TENANT, REF)
    assert result.meets(min_sharpness=0.55, max_glare=0.30, min_resolution_px=1000) is meets


class _Pillow:
    def __init__(self) -> None:
        self.opened: list[tuple[bytes, Any]] = []

    def open(self, stream: Any, formats: Any = None) -> str:
        self.opened.append((stream.read(), formats))
        return "imagen"


class _Tesseract:
    class Output:
        DICT = "dict"

    def image_to_data(self, image: str, **options: Any) -> dict[str, list[Any]]:
        return {"text": ["PEREZ"], "conf": [90]}


def _install_ocr(monkeypatch: pytest.MonkeyPatch) -> _Pillow:
    pillow = _Pillow()
    modules = {"pytesseract": _Tesseract(), "PIL.Image": pillow}
    monkeypatch.setattr(cv_providers, "_require", lambda name, package: modules[name])
    return pillow


@pytest.mark.parametrize(
    "data",
    [
        png_bytes(100, 100, animated=True),
        jpeg_bytes(100, 100, progressive=True, scans=101),
        jpeg_bytes(12001, 10000),
        jpeg_bytes(10000, 9000),
        b"imagen",
    ],
    ids=["animated-png", "101-scans", "over-120mp", "too-large-in-colour", "no-header"],
)
def test_the_local_ocr_never_opens_an_image_it_cannot_trust(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    pillow = _install_ocr(monkeypatch)
    with pytest.raises(ValidationError):
        TesseractOcr(_Storage(data)).detect_text(TENANT, REF)
    assert pillow.opened == []


def test_a_common_image_reaches_the_local_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    pillow = _install_ocr(monkeypatch)
    data = jpeg_bytes(1900, 1200)
    result = TesseractOcr(_Storage(data)).detect_text(TENANT, REF)
    assert [block.text for block in result.blocks] == ["PEREZ"]
    assert pillow.opened == [(data, ("JPEG", "PNG"))]
