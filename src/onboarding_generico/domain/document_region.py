"""Ubicación del retrato dentro del documento (ADR-0021).

La región del documento es la envolvente de los campos de identidad reconocidos por el OCR, no
la de todo el texto: imprimir texto cualquiera no la agranda. Es un filtro, no una prueba de
autenticidad: una foto pegada sobre el retrato queda dentro de la región.

Las coordenadas son proporciones de la imagen (0 a 1) y **no se registran** en logs, auditoría
ni métricas.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from types import MappingProxyType
from typing import Final

from .enums import StrEnum
from .identity import normalize_id_number, normalize_text

#: Holgura para el redondeo a diezmilésimas con que se guarda la región.
_ROUNDING: Final[float] = 0.00011
#: Cuánto puede salirse de la imagen la caja de un rostro cortado por el borde.
_FACE_OVERFLOW: Final[float] = 0.05
#: Error de coma flotante admitido en los bordes de la proporción del rostro.
_FLOAT_ERROR: Final[float] = 1e-9

_DMY = re.compile(r"(?<!\d)(?=(\d{1,2})[ ./-]{1,3}(\d{1,2})[ ./-]{1,3}(\d{4})(?!\d))")
_YMD = re.compile(r"(?<!\d)(?=(\d{4})[ ./-]{1,3}(\d{1,2})[ ./-]{1,3}(\d{1,2})(?!\d))")


@dataclass(frozen=True, slots=True)
class BoundingBox:
    """Caja normalizada al intervalo [0, 1] respecto del tamaño de la imagen."""

    left: float
    top: float
    width: float
    height: float


@dataclass(frozen=True, slots=True)
class PortraitPolicy:
    """Parámetros de plataforma, **por calibrar con fotos reales**.

    Son constantes: ningún inquilino puede aflojarlos.
    """

    margin: float = 0.6
    min_fields: int = 3
    min_inside: float = 0.95
    min_face_ratio: float = 0.01
    max_face_ratio: float = 0.25
    #: Topes de la caja de un bloque para aceptarla como una línea de texto.
    max_line_height: float = 0.10
    max_line_area: float = 0.08
    #: Tope de superficie de la envolvente de los campos respecto de la imagen.
    max_region_area: float = 0.50


PORTRAIT_POLICY: Final[PortraitPolicy] = PortraitPolicy()


class DocumentFaceCheck(StrEnum):
    """Resultado del control, en el orden en que se evalúa."""

    NO_GEOMETRY = "NO_GEOMETRY"
    NO_PORTRAIT = "NO_PORTRAIT"
    OUTSIDE = "OUTSIDE"
    IMPLAUSIBLE_SIZE = "IMPLAUSIBLE_SIZE"
    INSIDE = "INSIDE"


#: Código numérico **estable** de cada resultado, para la evidencia (solo admite números).
#: No se renumera: las evidencias guardadas lo conservan.
FACE_CHECK_CODES: Final[Mapping[DocumentFaceCheck, float]] = MappingProxyType(
    {
        DocumentFaceCheck.NO_GEOMETRY: 1.0,
        DocumentFaceCheck.NO_PORTRAIT: 2.0,
        DocumentFaceCheck.OUTSIDE: 3.0,
        DocumentFaceCheck.IMPLAUSIBLE_SIZE: 4.0,
        DocumentFaceCheck.INSIDE: 5.0,
    }
)


def locate_text_area(
    lines: Sequence[tuple[str, BoundingBox | None]], claims: Mapping[str, str]
) -> BoundingBox | None:
    """Envolvente de los bloques donde aparecen los campos; `None` si no alcanzan.

    Todo campo con valor en `claims` debe anclar en exactamente un bloque con forma de línea de
    texto; si uno solo no lo hace, no hay región. Tampoco la hay con un bloque que contenga a
    otro de los anclados, ni con una envolvente que abarque demasiada imagen. Esto reduce, pero
    **no impide**, que texto impreso fuera del documento desplace la región (ADR-0021).
    """
    anchors: dict[int, BoundingBox] = {}
    fields = 0
    for name in ("id_number", "first_name", "last_name", "birth_date", "expiry_date"):
        value = claims.get(name)
        if not value:
            continue
        if name == "id_number":
            hits = _id_blocks(lines, value)
        elif name in ("first_name", "last_name"):
            hits = _name_blocks(lines, value)
        else:
            hits = _date_blocks(lines, value)
        if len(hits) != 1:
            return None
        box = lines[hits[0]][1]
        if box is None or not _is_line_box(box):
            return None
        anchors[hits[0]] = box
        fields += 1
    if fields < PORTRAIT_POLICY.min_fields:
        return None
    if any(
        _contains(outer, inner)
        for index, outer in anchors.items()
        for other, inner in anchors.items()
        if index != other
    ):
        return None
    left = min(box.left for box in anchors.values())
    top = min(box.top for box in anchors.values())
    area = BoundingBox(
        left=left,
        top=top,
        width=max(box.left + box.width for box in anchors.values()) - left,
        height=max(box.top + box.height for box in anchors.values()) - top,
    )
    if area.width * area.height > PORTRAIT_POLICY.max_region_area:
        return None
    return area if _is_within(area, _ROUNDING) else None


def check_faces(area: BoundingBox | None, faces: Sequence[BoundingBox] | None) -> DocumentFaceCheck:
    """Comprueba que los rostros del documento caigan en su zona y con un tamaño plausible."""
    if faces is None:
        return DocumentFaceCheck.NO_GEOMETRY
    if not faces:
        return DocumentFaceCheck.NO_PORTRAIT
    if (
        area is None
        or not _is_within(area, _ROUNDING)
        or not all(_is_within(face, _FACE_OVERFLOW) for face in faces)
    ):
        return DocumentFaceCheck.NO_GEOMETRY
    margin_x = PORTRAIT_POLICY.margin * area.width
    margin_y = PORTRAIT_POLICY.margin * area.height
    left = max(area.left - margin_x, 0.0)
    top = max(area.top - margin_y, 0.0)
    right = min(area.left + area.width + margin_x, 1.0)
    bottom = min(area.top + area.height + margin_y, 1.0)
    for face in faces:
        overlap_x = max(min(face.left + face.width, right) - max(face.left, left), 0.0)
        overlap_y = max(min(face.top + face.height, bottom) - max(face.top, top), 0.0)
        if overlap_x * overlap_y < PORTRAIT_POLICY.min_inside * face.width * face.height:
            return DocumentFaceCheck.OUTSIDE
    # La proporción se mide contra la región ampliada sin recortar a la imagen.
    expanded = (area.width + 2 * margin_x) * (area.height + 2 * margin_y)
    ratio = max(face.width * face.height for face in faces) / expanded
    if not (
        PORTRAIT_POLICY.min_face_ratio - _FLOAT_ERROR
        <= ratio
        <= PORTRAIT_POLICY.max_face_ratio + _FLOAT_ERROR
    ):
        return DocumentFaceCheck.IMPLAUSIBLE_SIZE
    return DocumentFaceCheck.INSIDE


def _is_finite_box(box: BoundingBox) -> bool:
    sides = (box.left, box.top, box.width, box.height)
    return all(math.isfinite(side) for side in sides) and box.width > 0 and box.height > 0


def _is_within(box: BoundingBox, overflow: float) -> bool:
    return (
        _is_finite_box(box)
        and box.left >= -overflow
        and box.top >= -overflow
        and box.left + box.width <= 1.0 + overflow
        and box.top + box.height <= 1.0 + overflow
    )


def _is_line_box(box: BoundingBox) -> bool:
    return (
        _is_finite_box(box)
        and box.height <= PORTRAIT_POLICY.max_line_height
        and box.width * box.height <= PORTRAIT_POLICY.max_line_area
    )


def _contains(outer: BoundingBox, inner: BoundingBox) -> bool:
    return (
        outer.left <= inner.left + _ROUNDING
        and outer.top <= inner.top + _ROUNDING
        and outer.left + outer.width >= inner.left + inner.width - _ROUNDING
        and outer.top + outer.height >= inner.top + inner.height - _ROUNDING
    )


def _id_blocks(lines: Sequence[tuple[str, BoundingBox | None]], value: str) -> list[int]:
    target = normalize_id_number(value)
    if not target:
        return []
    return [
        index
        for index, (text, _) in enumerate(lines)
        if any(normalize_id_number(token) == target for token in text.split())
    ]


def _name_blocks(lines: Sequence[tuple[str, BoundingBox | None]], value: str) -> list[int]:
    words = normalize_text(value).split()
    if not words:
        return []
    texts = [normalize_text(text).split() for text, _ in lines]
    together = [
        index
        for index, found in enumerate(texts)
        if any(found[i : i + len(words)] == words for i in range(len(found) - len(words) + 1))
    ]
    if together:
        return together
    # No aparecen juntas: cada palabra debe estar en exactamente un bloque, el mismo para todas.
    places = [[index for index, found in enumerate(texts) if word in found] for word in words]
    if all(len(place) == 1 and place == places[0] for place in places):
        return places[0]
    return []


def _date_blocks(lines: Sequence[tuple[str, BoundingBox | None]], value: str) -> list[int]:
    try:
        wanted = date.fromisoformat(value)
    except ValueError:
        return []
    target = (wanted.year, wanted.month, wanted.day)
    hits = []
    for index, (text, _) in enumerate(lines):
        found = {(int(y), int(m), int(d)) for d, m, y in _DMY.findall(text)}
        found |= {(int(y), int(m), int(d)) for y, m, d in _YMD.findall(text)}
        if target in found:
            hits.append(index)
    return hits


__all__ = [
    "FACE_CHECK_CODES",
    "PORTRAIT_POLICY",
    "BoundingBox",
    "DocumentFaceCheck",
    "PortraitPolicy",
    "check_faces",
    "locate_text_area",
]
