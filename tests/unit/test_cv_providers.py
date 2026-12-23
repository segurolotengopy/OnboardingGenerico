"""`OpenCvAlignment` mide la calidad y devuelve la misma imagen, sin enderezar."""

from __future__ import annotations

from typing import Any

import pytest

from onboarding_generico.adapters.providers import cv_providers
from onboarding_generico.adapters.providers.cv_providers import OpenCvAlignment
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import MissingDependencyError

TENANT = TenantId("acme")
KEY = "tenants/acme/sessions/s/DOC_FRONT"
REF = ObjectRef(uri=f"s3://b/{KEY}", bucket="b", key=KEY, sha256="0" * 64)


class _Grey:
    size = 1000

    def __gt__(self, limit: int) -> Any:
        assert limit == 245
        return type("_Mask", (), {"sum": lambda self: 100})()


class _Laplacian:
    def var(self) -> float:
        return 400.0


class _Image:
    shape = (1200, 1900, 3)


class _Cv2:
    """Solo lo que se usa: cualquier intento de detectar contornos fallaría."""

    IMREAD_COLOR = 1
    COLOR_BGR2GRAY = 6
    CV_64F = 6

    def __init__(self, image: Any) -> None:
        self.image = image

    def imdecode(self, buffer: Any, flags: int) -> Any:
        return self.image

    def cvtColor(self, image: Any, code: int) -> _Grey:  # noqa: N802 - nombre de OpenCV
        return _Grey()

    def Laplacian(self, grey: Any, depth: int) -> _Laplacian:  # noqa: N802 - nombre de OpenCV
        return _Laplacian()


class _Numpy:
    uint8 = "uint8"

    def frombuffer(self, raw: bytes, dtype: str) -> bytes:
        return raw


class _Storage:
    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        return b"imagen"


def _install(monkeypatch: pytest.MonkeyPatch, image: Any) -> None:
    modules = {"cv2": _Cv2(image), "numpy": _Numpy()}
    monkeypatch.setattr(cv_providers, "_require", lambda name, package: modules[name])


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
