"""Lo que comparten `BedrockLlm` y `ClaudeOnVertexLlm` al leer un documento con un modelo.

La herramienta que se pide, la validación de la respuesta y la preparación de la imagen son las
mismas en las dos nubes; cada adaptador conserva su llamada, sus errores y su límite de tamaño.

No importa ningún SDK de nube. OpenCV se importa dentro de la función que reduce la imagen.
"""

from __future__ import annotations

import base64
import importlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..domain.value_objects import ObjectRef, TenantId
from ..errors import (
    MissingDependencyError,
    ProviderContractViolationError,
    TenantIsolationError,
    ValidationError,
)
from .document_fields import session_of, sniff_image_type

#: Intentos para que una imagen mayor entre en el límite: lado mayor en píxeles y calidad JPEG.
REDUCTIONS = ((4096, 92), (3072, 90), (2560, 85), (2048, 80), (1600, 75))

#: Píxeles que puede declarar una imagen que se vaya a decodificar. Una cabecera que declara
#: más, o un lado nulo, se rechaza antes de decodificar.
MAX_DECODED_PIXELS = 120_000_000
#: Memoria que se admite para decodificar una imagen, estimada por `_decode_bytes`.
MAX_DECODE_BYTES = 600_000_000
#: Inicios de trama JPEG admitidos: secuencial y progresivo, con Huffman o aritmética.
_JPEG_FRAMES = (0xC0, 0xC1, 0xC2, 0xC9, 0xCA)
_JPEG_PROGRESSIVE = (0xC2, 0xCA)

TOOL_NAME = "emit_identity_claims"
TOOL_INSTRUCTION = (
    f"Responda únicamente con una llamada a la herramienta {TOOL_NAME}. Si no puede leer un "
    "campo obligatorio, envíelo como texto vacío; si no puede leer uno opcional, omítalo. No "
    "agregue campos."
)
_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "object": Mapping,
    "array": list,
}


@dataclass(frozen=True, slots=True)
class ImageHeader:
    """Lo que la cabecera dice de una imagen, sin decodificarla."""

    width: int
    height: int
    #: Memoria de los coeficientes que un JPEG progresivo o de varias pasadas guarda enteros,
    #: aunque se decodifique reducido.
    coefficient_bytes: int = 0


def tool_definition(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Herramienta con la que el modelo entrega los campos."""
    return {
        "name": TOOL_NAME,
        "description": "Emite los campos de identidad extraídos del documento.",
        "input_schema": dict(schema),
    }


def tool_claims(
    calls: Sequence[tuple[Any, Any]],
    stop_reason: Any,
    schema: Mapping[str, Any],
    *,
    provider_id: str,
) -> dict[str, Any]:
    """Entrada de la única llamada a la herramienta, completa y conforme al esquema.

    `calls` son los pares `(nombre, entrada)` de los bloques `tool_use` de la respuesta.
    Cualquier otra cosa (texto libre, rechazo, respuesta cortada, otra herramienta, campos de
    más, de menos o de otro tipo) es un incumplimiento del proveedor y no llega a decidirse.
    """
    if (
        len(calls) != 1
        or calls[0][0] != TOOL_NAME
        or stop_reason != "tool_use"
        or not _conforms(calls[0][1], schema)
    ):
        raise ProviderContractViolationError(
            "el modelo no emitió la herramienta esperada", provider_id=provider_id
        )
    return dict(calls[0][1])


def require_scope(tenant_id: TenantId, refs: Sequence[ObjectRef]) -> None:
    """Todas las imágenes son del inquilino y de una sola sesión.

    El puerto no recibe la sesión: aquí solo se impide mezclar sesiones en una llamada.
    """
    sessions: set[str] = set()
    for ref in refs:
        if not ref.key.startswith(f"tenants/{tenant_id.value}/"):
            raise TenantIsolationError(
                "la referencia apunta fuera del alcance del tenant", tenant_id=tenant_id.value
            )
        session = session_of(ref)
        if session in ("", ".", ".."):
            raise ValidationError("la imagen no pertenece a una sesión", field="image")
        sessions.add(session)
    if len(sessions) > 1:
        raise ValidationError("las imágenes deben ser de la misma sesión", field="image")


def image_type(data: bytes) -> str:
    """Tipo de la imagen según su contenido; la extensión y lo declarado no cuentan."""
    media_type = sniff_image_type(data)
    if not media_type.startswith("image/"):
        raise ValidationError("la imagen del documento no es JPEG ni PNG", field="image")
    return media_type


def image_block(data: bytes, *, max_bytes: int, max_side: int | None = None) -> dict[str, Any]:
    """Bloque de imagen en base64, reducida si supera `max_bytes` o `max_side` píxeles de lado.

    Sin `max_side` no se miran las dimensiones. Con él se leen de la cabecera, sin decodificar.
    """
    media_type = image_type(data)
    too_wide = False
    if max_side is not None:
        header = read_header(data)
        too_wide = header is not None and max(header.width, header.height) > max_side
    if too_wide or len(data) > max_bytes:
        # Solo cambia la copia que se envía: el OCR y el retrato usan el objeto guardado.
        data = reduce_image(data, max_bytes=max_bytes, max_side=max_side)
        media_type = "image/jpeg"
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": encoded},
    }


def reduce_image(data: bytes, *, max_bytes: int, max_side: int | None = None) -> bytes:
    """Copia JPEG que cabe en `max_bytes` y en `max_side`, girada según la orientación EXIF.

    Una imagen que no entra en `MAX_DECODE_BYTES` a tamaño completo se decodifica ya reducida a
    la mitad, un cuarto o un octavo; sin cabecera legible no se decodifica.
    """
    header = read_header(data)
    if header is None:
        raise ValidationError("la imagen del documento no se puede leer", field="image")
    factor = next((n for n in (1, 2, 4, 8) if _decode_bytes(header, channels=3, factor=n)), None)
    if factor is None:
        raise ValidationError("la imagen del documento es demasiado grande", field="image")
    try:
        cv2 = importlib.import_module("cv2")
        numpy = importlib.import_module("numpy")
    except ImportError as exc:
        raise MissingDependencyError("opencv-python-headless", "aws-vision") from exc
    try:
        # `IMREAD_COLOR` y sus variantes reducidas aplican la orientación EXIF, que la copia ya
        # no lleva.
        flags = cv2.IMREAD_COLOR if factor == 1 else getattr(cv2, f"IMREAD_REDUCED_COLOR_{factor}")
        image = cv2.imdecode(numpy.frombuffer(data, dtype=numpy.uint8), flags)
        if image is None:
            raise ValidationError("la imagen del documento no se puede leer", field="image")
        height, width = image.shape[:2]
        for side, quality in REDUCTIONS:
            scale = min(1.0, min(side, max_side or side) / max(height, width))
            resized = cv2.resize(
                image,
                (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
            done, buffer = cv2.imencode(".jpg", resized, [cv2.IMWRITE_JPEG_QUALITY, quality])
            encoded: bytes = buffer.tobytes() if done else b""
            if 0 < len(encoded) <= max_bytes:
                return encoded
    except cv2.error:
        # Sin encadenar la causa: su mensaje puede describir el contenido.
        raise ValidationError("la imagen del documento no se puede leer", field="image") from None
    raise ValidationError("la imagen del documento es demasiado grande", field="image")


def read_header(data: bytes) -> ImageHeader | None:
    """Cabecera de una imagen PNG o JPEG; `None` si no es una de las dos o no se puede leer.

    Es el paso previo a decodificar con OpenCV. Rechaza con `ValidationError` las dimensiones
    nulas o mayores que `MAX_DECODED_PIXELS` y los PNG animados.

    Memoria medida el 23/12/2026 con OpenCV 5.1.0 (las versiones del zip de Lambda), un proceso
    por caso, pico de `ru_maxrss` con unos 45 MiB de intérprete y bibliotecas, imágenes de
    120 millones de píxeles:

    - en color, `imdecode` pide dos copias: unos 730 MiB (PNG o JPEG secuencial);
    - en grises, PNG y JPEG secuencial: unos 275 MiB;
    - reducido a la mitad en color: 215 MiB (JPEG secuencial), 475 MiB (PNG y progresivo 4:2:0),
      815 MiB (progresivo 4:4:4) y 1 045 MiB (progresivo CMYK);
    - PNG animado: hasta 1 760 MiB, también en grises.

    Los coeficientes de un JPEG progresivo o de varias pasadas no se reducen con la escala: por
    eso se cuentan aparte y algunos se rechazan aunque no lleguen a `MAX_DECODED_PIXELS`.

    Con `MAX_DECODE_BYTES`, los dos caminos del repositorio (medida de calidad y copia para el
    modelo) medidos igual: fotos de 12, 48 y 50 millones de píxeles, secuenciales o
    progresivas, de 60 a 351 MiB; con 120 millones, ningún caso admitido pasa de 511 MiB
    (536 MB).
    """
    if data.startswith(b"\xff\xd8\xff"):
        header = _jpeg_header(data)
    elif data.startswith(b"\x89PNG\r\n\x1a\n"):
        header = _png_header(data)
    else:
        return None
    if header is not None and not 0 < header.width * header.height <= MAX_DECODED_PIXELS:
        raise ValidationError(
            "las dimensiones de la imagen del documento no son admisibles", field="image"
        )
    return header


def full_size_channels(header: ImageHeader) -> int:
    """Canales con los que se puede decodificar a tamaño completo: 3 (color) o 1 (grises).

    Para medir calidad: reducir la escala cambiaría la nitidez.
    """
    for channels in (3, 1):
        if _decode_bytes(header, channels=channels):
            return channels
    raise ValidationError("la imagen del documento es demasiado grande", field="image")


def _decode_bytes(header: ImageHeader, *, channels: int, factor: int = 1) -> int:
    """Memoria estimada para decodificar; 0 si supera `MAX_DECODE_BYTES`.

    OpenCV mantiene dos copias del resultado mientras decodifica.
    """
    width, height = -(-header.width // factor), -(-header.height // factor)
    needed = header.coefficient_bytes + 2 * channels * width * height
    return needed if needed <= MAX_DECODE_BYTES else 0


def _png_header(data: bytes) -> ImageHeader | None:
    if data[12:16] != b"IHDR" or len(data) < 24:
        return None
    position = 8
    while position + 8 <= len(data):
        kind = data[position + 4 : position + 8]
        if kind == b"acTL":
            raise ValidationError("la imagen del documento no puede ser animada", field="image")
        if kind == b"IEND":
            break
        position += 12 + int.from_bytes(data[position : position + 4], "big")
    return ImageHeader(int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))


def _jpeg_header(data: bytes) -> ImageHeader | None:
    """Trama y primera pasada de un JPEG, recorriendo los marcadores como libjpeg."""
    frame: tuple[int, bytes] | None = None
    position = 2
    while True:
        # Igual que libjpeg: los bytes ajenos entre segmentos y el relleno 0xFF se saltan.
        position = data.find(b"\xff", position)
        if position < 0:
            return None
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            return None
        marker = data[position]
        position += 1
        if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD8:  # Sin longitud.
            continue
        length = int.from_bytes(data[position : position + 2], "big")
        segment = data[position + 2 : position + length]
        if marker in _JPEG_FRAMES:
            frame = marker, segment
        elif marker == 0xDA:  # Primera pasada.
            return None if frame is None or not segment else _jpeg_size(*frame, segment[0])
        elif marker == 0xD9:
            return None
        position += max(length, 2)


def _jpeg_size(marker: int, frame: bytes, scanned: int) -> ImageHeader | None:
    """Tamaño y coeficientes: `frame` es el segmento de la trama y `scanned`, sus canales."""
    count = frame[5] if len(frame) > 5 else 0
    if not count or len(frame) < 6 + 3 * count:
        return None
    height, width = int.from_bytes(frame[1:3], "big"), int.from_bytes(frame[3:5], "big")
    factors = [(frame[7 + 3 * i] >> 4, frame[7 + 3 * i] & 0x0F) for i in range(count)]
    widest, tallest = max(h for h, _ in factors), max(v for _, v in factors)
    if not widest or not tallest:
        return None
    coefficients = 0
    if marker in _JPEG_PROGRESSIVE or scanned < count:
        samples = sum(h * v for h, v in factors)
        coefficients = 2 * width * height * samples // (widest * tallest)
    return ImageHeader(width, height, coefficients)


def _conforms(data: Any, schema: Mapping[str, Any]) -> bool:
    """Campos obligatorios presentes, ninguno de más, y tipo y catálogo de cada uno."""
    if not isinstance(data, Mapping) or not set(schema.get("required", ())) <= set(data):
        return False
    properties = schema.get("properties", {})
    for name, value in data.items():
        rules = properties.get(name)
        if rules is None or not isinstance(value, _JSON_TYPES.get(rules.get("type"), object)):
            return False
        if "enum" in rules and value not in rules["enum"]:
            return False
    return True
