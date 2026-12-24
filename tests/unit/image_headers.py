"""Cabeceras PNG y JPEG sintéticas: declaran dimensiones sin llevar una imagen."""

from __future__ import annotations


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
) -> bytes:
    """JPEG con APP0, trama y primera pasada, rellenado hasta `size` bytes."""
    frame = bytes([8]) + height.to_bytes(2, "big") + width.to_bytes(2, "big")
    frame += bytes([len(sampling)])
    frame += b"".join(bytes([i + 1, factor, 0]) for i, factor in enumerate(sampling))
    scan = bytes([len(sampling) if scanned is None else scanned]) + bytes(5)
    data = b"\xff\xd8" + _segment(0xE0, b"ab")
    data += _segment(0xC2 if progressive else 0xC0, frame) + _segment(0xDA, scan)
    return data + bytes(max(0, size - len(data)))


def png_bytes(width: int, height: int, size: int = 0, *, animated: bool = False) -> bytes:
    """PNG con `IHDR` (y `acTL` si es animado), rellenado hasta `size` bytes."""
    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    data = b"\x89PNG\r\n\x1a\n" + len(ihdr).to_bytes(4, "big") + b"IHDR" + ihdr + bytes(4)
    if animated:
        data += (8).to_bytes(4, "big") + b"acTL" + bytes(12)
    return data + bytes(max(0, size - len(data)))
