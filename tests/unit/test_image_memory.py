"""Imágenes que inflan la memoria o la CPU, rechazadas antes de decodificar."""

from __future__ import annotations

import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest
from image_headers import jpeg_bytes, png_bytes, png_chunk

from onboarding_generico.adapters import document_model
from onboarding_generico.adapters.providers import cv_providers
from onboarding_generico.adapters.providers.cv_providers import InsightFaceMatch, OpenCvAlignment
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import ValidationError

TENANT = TenantId("acme")
KEY = "tenants/acme/sessions/s/DOC_FRONT"
REF = ObjectRef(uri=f"s3://b/{KEY}", bucket="b", key=KEY, sha256="0" * 64)

#: 7,9 MB que ocupan unos 7,7 KB: justo por debajo del tope por bloque de libpng.
_BOMB = zlib.compress(b"A" * 7_900_000, 9)
_ZTXT = png_chunk(b"zTXt", b"k\x00\x00" + _BOMB)
_ITXT = png_chunk(b"iTXt", b"k\x00\x01\x00\x00\x00" + _BOMB)
_ICCP = png_chunk(b"iCCP", b"k\x00\x00" + _BOMB)

ORDINARY = (
    png_chunk(b"pHYs", bytes(9))
    + png_chunk(b"tEXt", b"Software\x00escaner")
    + png_chunk(b"iCCP", b"sRGB\x00\x00" + zlib.compress(bytes(3000)))
    + png_chunk(b"iTXt", b"XML:com.adobe.xmp\x00\x00\x00\x00\x00" + b"<x/>" * 40_000)
    + png_chunk(b"eXIf", b"II*\x00" + bytes(200))
)


def _png(chunks: bytes = b"", tail: bytes = b"") -> bytes:
    return png_bytes(1200, 800, chunks=chunks) + tail


_HOSTILE = {
    "ztxt-150": _png(_ZTXT * 150),
    "ztxt-400": _png(_ZTXT * 400),
    "itxt-150": _png(_ITXT * 150),
    "iccp-150": _png(_ICCP * 150),
    "text-over": _png(png_chunk(b"tEXt", b"k\x00" + bytes(1024 * 1024))),
    "many-empty": _png(png_chunk(b"tIME", b"") * 100_000),
    "unknown": _png(png_chunk(b"prVt", b"x")),
    "second-ihdr": _png(png_chunk(b"IHDR", bytes(13))),
    "no-iend": _png()[:-12],
    "truncated": _png(png_chunk(b"tEXt", b"abc"))[:40],
    "length-past-end": _png()[:-12] + (10**9).to_bytes(4, "big") + b"tEXt",
    "ihdr-not-first": _png()[:8] + png_chunk(b"pHYs", bytes(9)) + _png()[8:],
}


class _Storage:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        return self.data


@pytest.mark.parametrize("data", _HOSTILE.values(), ids=_HOSTILE)
def test_a_hostile_png_is_rejected_on_every_decoding_path(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    _assert_rejected_on_every_path(monkeypatch, data)


def _assert_rejected_on_every_path(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    def _no_decoder(name: str, package: str = "") -> Any:
        return object()  # cualquier uso del decodificador fallaría con AttributeError

    monkeypatch.setattr(cv_providers, "_require", _no_decoder)
    monkeypatch.setattr(document_model.importlib, "import_module", _no_decoder)
    with pytest.raises(ValidationError):
        OpenCvAlignment(_Storage(data)).align(TENANT, REF)
    with pytest.raises(ValidationError):
        InsightFaceMatch(_Storage(data))._embed(None, None, TENANT, REF)
    with pytest.raises(ValidationError):
        document_model.reduce_image(data, max_bytes=1000)
    with pytest.raises(ValidationError):
        document_model.image_block(data, max_bytes=10_000_000, max_side=8000)


@pytest.mark.parametrize(
    "data",
    [_png(ORDINARY), _png(ORDINARY, tail=_ZTXT * 150)],
    ids=["ordinary", "after-iend"],
)
def test_an_ordinary_png_is_accepted(data: bytes) -> None:
    header = document_model.read_header(data)
    assert header is not None and (header.width, header.height) == (1200, 800)
    document_model.require_full_size(header)


def test_the_compressed_chunks_are_bounded_and_counted() -> None:
    one = png_chunk(b"zTXt", b"k\x00\x00" + bytes(1000))
    header = document_model.read_header(_png(one * 3))
    assert header is not None and header.metadata_bytes == 3 * len(one) * 1032
    assert document_model.MAX_PNG_COMPRESSED_BYTES * 1032 < 68_000_000


def _filled(kind: bytes, length: int) -> bytes:
    """Bloque de `length` bytes de cuerpo de relleno; el `iTXt` va sin comprimir."""
    head = b"k\x00\x00\x00\x00\x00" if kind == b"iTXt" else b"k\x00\x00"
    return png_chunk(kind, head + b"x" * (length - len(head)))


def _compressed_itxt(length: int) -> bytes:
    return png_chunk(b"iTXt", b"k\x00\x01\x00\x00\x00" + b"x" * (length - 6))


_PLAIN_FULL = document_model.MAX_PNG_PLAIN_BYTES - 12
_COMPRESSED_FULL = document_model.MAX_PNG_COMPRESSED_BYTES - 12


@pytest.mark.parametrize(
    "chunks",
    [
        _filled(b"zTXt", 200_000),
        _filled(b"iCCP", 200_000),
        _compressed_itxt(200_000),
        _filled(b"tEXt", 600_000) * 2,
        _filled(b"zTXt", 40_000) * 2,
        _filled(b"tEXt", _PLAIN_FULL + 1),
        _filled(b"zTXt", _COMPRESSED_FULL + 1),
    ],
    ids=["ztxt", "iccp", "itxt-compressed", "two-text", "two-ztxt", "plain+1", "compressed+1"],
)
def test_the_png_chunks_over_their_bound_are_rejected(chunks: bytes) -> None:
    with pytest.raises(ValidationError):
        document_model.read_header(_png(chunks))


@pytest.mark.parametrize(
    "chunks",
    [
        _filled(b"tEXt", 200_000),
        _filled(b"iTXt", 200_000),
        _filled(b"tEXt", 600_000),
        _filled(b"zTXt", 40_000),
        _filled(b"tEXt", _PLAIN_FULL),
        _filled(b"zTXt", _COMPRESSED_FULL),
        _filled(b"tEXt", _PLAIN_FULL) + _filled(b"zTXt", _COMPRESSED_FULL),
    ],
    ids=["text", "itxt-plain", "one-text", "one-ztxt", "plain", "compressed", "both-full"],
)
def test_the_png_chunks_within_their_bound_are_accepted(chunks: bytes) -> None:
    assert document_model.read_header(_png(chunks)) is not None


#: Cabecera de otra pasada, de un canal y sin datos.
_SCAN = b"\xff\xda\x00\x08\x01" + bytes(5)


def _hidden_scans(marker: int) -> bytes:
    """Bloques encadenados: un marcador sin longitud seguido de `FFFF` y de pasadas.

    Leído con longitud, cada `FFFF` saltaría 64 KB y ocultaría las pasadas.
    """
    return (bytes([0xFF, marker, 0xFF, 0xFF]) + _SCAN * 7) * 20


def _with_dri(data: bytes) -> bytes:
    """Con intervalo de reinicio de una MCU."""
    return data[:2] + b"\xff\xdd\x00\x04\x00\x01" + data[2:]


@pytest.mark.parametrize(
    ("width", "height", "scans"),
    [(1000, 1000, 100), (10_000, 5_000, 24), (12_000, 10_000, 10)],
    ids=["100-scans", "50mp-24", "120mp-10"],
)
def test_a_progressive_jpeg_within_the_scan_bounds_is_accepted(
    width: int, height: int, scans: int
) -> None:
    header = document_model.read_header(jpeg_bytes(width, height, progressive=True, scans=scans))
    assert header is not None and header.scans == scans


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(1000, 1000, progressive=True, scans=101),
        jpeg_bytes(10_000, 5_000, progressive=True, scans=25),
        jpeg_bytes(1000, 1000, scanned=1, scans=101),
        _with_dri(jpeg_bytes(1000, 1000, progressive=True) + _hidden_scans(0x02)),
        jpeg_bytes(1000, 1000, progressive=True) + _hidden_scans(0x02),
        _with_dri(jpeg_bytes(1000, 1000, progressive=True) + _hidden_scans(0xBF)),
    ],
    ids=["101-scans", "50mp-25", "sequential-101", "hidden-dri", "hidden", "hidden-dri-bf"],
)
def test_a_jpeg_with_too_many_scans_is_rejected_on_every_decoding_path(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    _assert_rejected_on_every_path(monkeypatch, data)


@pytest.mark.parametrize(
    ("tail", "scans"),
    [
        (_SCAN * 2, 3),
        (b"\xff\xe1\x00\x06\xff\xda\xff\xda" + _SCAN, 2),
        (b"a\xff\x00b\xff\xd0c\xff\xff" + _SCAN, 2),
        (b"\xff\xff" + _SCAN, 2),
        (b"\xff\x01\xff\xd8" + _SCAN, 2),
        (b"\xff\x02\xff\xff" + _SCAN, 2),
        (b"\xff\xbf\xff\xff" + _SCAN, 2),
        (_SCAN + b"\xff\xd9" + _SCAN * 200, 2),
        (b"datos sin fin", 1),
        (b"\xff\xe1\xff\xff", 1),
    ],
    ids=[
        "plain",
        "inside-app1",
        "stuffed",
        "fill",
        "no-length",
        "ff02",
        "ffbf",
        "after-eoi",
        "no-eoi",
        "cut",
    ],
)
@pytest.mark.parametrize("mode", [{"progressive": True}, {"scanned": 1}], ids=["prog", "seq"])
def test_only_the_scans_libjpeg_would_read_are_counted(
    mode: dict[str, Any], tail: bytes, scans: int
) -> None:
    header = document_model.read_header(jpeg_bytes(1000, 1000, **mode) + tail)
    assert header is not None and header.scans == scans


def test_a_single_scan_sequential_jpeg_is_not_read_further() -> None:
    header = document_model.read_header(jpeg_bytes(1000, 1000) + _SCAN * 200)
    assert header is not None and header.scans == 1


@pytest.mark.parametrize("marker", [0x01, 0x02, 0xBF])
def test_a_marker_without_length_does_not_hide_the_first_scan(marker: int) -> None:
    data = jpeg_bytes(9000, 10)
    header = document_model.read_header(data[:2] + bytes([0xFF, marker, 0xFF, 0xFF]) + data[2:])
    assert header is not None and (header.width, header.height) == (9000, 10)


#: `COM` de longitud nula.
_EMPTY = b"\xff\xfe\x00\x00"


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(1000, 1000)[:2] + _EMPTY * 5000 + jpeg_bytes(1000, 1000)[2:],
        jpeg_bytes(1000, 1000)[:2] + b"\xff\x01" * 5000 + jpeg_bytes(1000, 1000)[2:],
        jpeg_bytes(1000, 1000, progressive=True) + _EMPTY * 5000,
    ],
    ids=["com-before-scan", "tem-before-scan", "com-between-scans"],
)
def test_a_jpeg_with_too_many_segments_is_rejected(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    with pytest.raises(ValidationError, match="demasiados segmentos"):
        document_model.read_header(data)
    _assert_rejected_on_every_path(monkeypatch, data)


def test_the_segment_bound_is_exact_and_skips_restarts_and_fill() -> None:
    data = jpeg_bytes(1000, 1000)  # APP0, trama y pasada: tres marcadores.
    full = _EMPTY * (document_model.MAX_JPEG_SEGMENTS - 3)
    noise = b"\xff\xd0\xff\x00\xff\xff" * 10_000
    assert document_model.read_header(data[:2] + full + noise + data[2:]) is not None
    with pytest.raises(ValidationError):
        document_model.read_header(data[:2] + full + _EMPTY + data[2:])


def test_a_progressive_jpeg_with_tables_per_scan_and_thumbnail_is_accepted() -> None:
    thumbnail = jpeg_bytes(160, 120) + b"\xff\xd9"
    exif = b"Exif\x00\x00" + thumbnail
    app1 = b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif
    table = b"\xff\xc4\x00\x15" + bytes(19)
    data = jpeg_bytes(1000, 1000, progressive=True) + (table + _SCAN) * 99 + b"\xff\xd9"
    header = document_model.read_header(data[:2] + app1 + data[2:])
    assert header is not None and (header.width, header.height, header.scans) == (1000, 1000, 100)


_PEAK = """
import sys
from onboarding_generico.adapters.providers.cv_providers import OpenCvAlignment
from onboarding_generico.domain.value_objects import ObjectRef, TenantId

data = open(sys.argv[1], "rb").read()


class Storage:
    def get(self, tenant, ref):
        return data


ref = ObjectRef(uri="s3://b/k", bucket="b", key="k", sha256="0" * 64)
try:
    outcome = str(OpenCvAlignment(Storage()).align(TenantId("acme"), ref).detected)
except Exception as exc:
    outcome = type(exc).__name__
# `VmHWM` y no `ru_maxrss`: en Linux este último hereda el pico del proceso padre.
status = open("/proc/self/status").read()
print(outcome, int(status.split("VmHWM:")[1].split()[0]) // 1024)
"""


@pytest.mark.parametrize(
    ("case", "expected"), [("ztxt-150", "ValidationError"), ("ztxt-400", "ValidationError")]
)
def test_the_memory_peak_stays_bounded_with_opencv(
    tmp_path: Path, case: str, expected: str
) -> None:
    pytest.importorskip("cv2")
    path = tmp_path / "bloques.png"
    path.write_bytes(_HOSTILE[case])
    source = str(Path(__file__).resolve().parents[2] / "src")
    done = subprocess.run(  # noqa: S603 - intérprete propio y guion literal
        [sys.executable, "-c", _PEAK, str(path)],
        capture_output=True,
        text=True,
        check=True,
        env={"PYTHONPATH": source},
    )
    outcome, mebibytes = done.stdout.split()
    assert outcome == expected and int(mebibytes) < 200
