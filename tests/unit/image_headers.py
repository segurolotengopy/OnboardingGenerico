"""Cabeceras PNG y JPEG sintéticas: declaran dimensiones sin llevar una imagen."""

from __future__ import annotations

import zlib


def _segment(marker: int, body: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2, "big") + body


def jpeg_bytes(
    width: int,
    height: int,
    size: int = 0,
    *,
    progressive: bool = False,
    sampling: tuple[int, ...] = (0x22, 0x11, 0x11),
    scanned: int | None = None,
    scans: int = 1,
    frame_marker: int | None = None,
) -> bytes:
    """JPEG con APP0, trama y `scans` pasadas sin datos, rellenado hasta `size` bytes."""
    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big")
    frame += bytes([len(sampling)])
    frame += b"".join(bytes([i + 1, factor, 0]) for i, factor in enumerate(sampling))
    scan = bytes([len(sampling) if scanned is None else scanned]) + bytes(5)
    data = b"\xff\xd8" + _segment(0xE0, b"ab")
    marker = frame_marker or (0xC2 if progressive else 0xC0)
    data += _segment(marker, frame) + _segment(0xDA, scan) * scans
    return data + bytes(max(0, size - len(data)))


def png_chunk(kind: bytes, body: bytes) -> bytes:
    crc = zlib.crc32(kind + body).to_bytes(4, "big")
    return len(body).to_bytes(4, "big") + kind + body + crc


def png_bytes(
    width: int, height: int, size: int = 0, *, animated: bool = False, chunks: bytes = b""
) -> bytes:
    """PNG con `IHDR`, los bloques `chunks` e `IEND`, rellenado hasta `size` bytes tras él."""
    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    data = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr)
    if animated:
        data += png_chunk(b"acTL", bytes(8))
    data += chunks + png_chunk(b"IEND", b"")
    return data + bytes(max(0, size - len(data)))
