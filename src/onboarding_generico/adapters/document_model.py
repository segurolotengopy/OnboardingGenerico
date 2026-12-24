"""Lo que comparten `BedrockLlm` y `ClaudeOnVertexLlm` al leer un documento con un modelo.

La herramienta que se pide, la validación de la respuesta y la preparación de la imagen son las
mismas en las dos nubes; cada adaptador conserva su llamada, sus errores y su límite de tamaño.

No importa ningún SDK de nube. OpenCV se importa dentro de la función que reduce la imagen.
"""

from __future__ import annotations

import base64
import importlib
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..domain.value_objects import ObjectRef, TenantId
from ..errors import (
    MissingDependencyError,
    ProviderContractViolationError,
    ValidationError,
)
from ..observability import tenant_scope_error
from .document_fields import session_of, sniff_image_type

#: Intentos para que una imagen mayor entre en el límite: lado mayor en píxeles y calidad JPEG.
REDUCTIONS = ((4096, 92), (3072, 90), (2560, 85), (2048, 80), (1600, 75))

#: Píxeles que puede declarar una imagen que se vaya a decodificar. Una cabecera que declara
#: más, o un lado nulo, se rechaza antes de decodificar.
MAX_DECODED_PIXELS = 120_000_000
#: Memoria que se admite para decodificar una imagen, estimada por `_decode_bytes`.
MAX_DECODE_BYTES = 520_000_000
#: Bloques PNG admitidos además de `IHDR`, `IDAT` e `IEND`: paleta y auxiliares de cámaras,
#: escáneres y editores corrientes. Cualquier otro se rechaza.
_PNG_ALLOWED = frozenset(
    {
        b"PLTE",
        b"gAMA",
        b"cHRM",
        b"sRGB",
        b"cICP",
        b"pHYs",
        b"tIME",
        b"bKGD",
        b"tRNS",
        b"sBIT",
        b"oFFs",
        b"vpAg",
        b"iDOT",
        b"eXIf",
        b"tEXt",
        b"iTXt",
        b"zTXt",
        b"iCCP",
    }
)
#: Total admitido de los bloques PNG que libpng descomprime y conserva (`zTXt`, `iCCP` e `iTXt`
#: comprimido). Deflate no expande más de 1 032 veces: acota lo descomprimido a 68 MB.
MAX_PNG_COMPRESSED_BYTES = 64 * 1024
#: Total admitido del resto de los bloques permitidos (todo menos `IHDR`, `IDAT` e `IEND`).
MAX_PNG_PLAIN_BYTES = 1024 * 1024
_DEFLATE_MAX_RATIO = 1032
#: Inicios de trama JPEG admitidos: secuencial y progresivo, con Huffman o aritmética.
_JPEG_FRAMES = (0xC0, 0xC1, 0xC2, 0xC9, 0xCA)
_JPEG_PROGRESSIVE = (0xC2, 0xCA)
#: Pasadas admitidas en un JPEG y producto admitido de píxeles por pasadas: libjpeg recorre la
#: imagen entera en cada una, también si la pasada no aporta nada.
MAX_JPEG_SCANS = 100
MAX_JPEG_SCAN_PIXELS = 1_200_000_000
#: Marcadores admitidos en un JPEG, contados hasta la primera pasada y, si hay varias, hasta
#: `FFD9`. Los reinicios, el relleno y `FF00` no cuentan.
MAX_JPEG_SEGMENTS = 4096
#: Marcador JPEG: salta `FF00`, los reinicios y el relleno.
_JPEG_MARKER = re.compile(rb"\xff[\x01-\xcf\xd8-\xfe]")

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
    #: Coeficientes que un JPEG progresivo o de varias pasadas guarda enteros, sea cual sea la
    #: escala. libjpeg los libera antes de que OpenCV haga la segunda copia.
    coefficient_bytes: int = 0
    #: Bloques comprimidos de un PNG una vez descomprimidos, que libpng conserva.
    metadata_bytes: int = 0
    #: Pasadas de un JPEG progresivo o de varias pasadas.
    scans: int = 1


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
            raise tenant_scope_error(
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

    Sin `max_side` no se miran las dimensiones. Con él se leen de la cabecera, sin decodificar,
    y una imagen sin cabecera legible se rechaza.
    """
    media_type = image_type(data)
    too_wide = False
    if max_side is not None:
        header = read_header(data)
        if header is None:
            raise ValidationError("la imagen del documento no se puede leer", field="image")
        too_wide = max(header.width, header.height) > max_side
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
    nulas o mayores que `MAX_DECODED_PIXELS`, los PNG mal formados o animados y los bloques PNG
    fuera de la lista permitida o por encima de sus topes, y los JPEG con más marcadores que
    `MAX_JPEG_SEGMENTS`, con más pasadas que `MAX_JPEG_SCANS` o cuyo producto de píxeles por
    pasadas supera `MAX_JPEG_SCAN_PIXELS`.

    Memoria medida el 23/12/2026 con OpenCV 5.1.0 (las versiones del zip de Lambda), un proceso
    por caso, pico de `ru_maxrss` con unos 45 MiB de intérprete y bibliotecas, imágenes de
    120 millones de píxeles:

    - en color, `imdecode` pide dos copias: unos 730 MiB (PNG o JPEG secuencial);
    - en grises, PNG y JPEG secuencial: unos 275 MiB;
    - reducido a la mitad en color: 215 MiB (JPEG secuencial), 475 MiB (PNG y progresivo 4:2:0),
      815 MiB (progresivo 4:4:4) y 1 045 MiB (progresivo CMYK);
    - PNG animado: hasta 1 760 MiB, también en grises;
    - PNG de 1200x800 con 150 bloques `zTXt` (1,2 MB): 1 187 MiB; con 400, 3 073 MiB;
    - con 64 KiB de bloques `zTXt`, el tope: 113 MiB;
    - JPEG de 12 MB de metadatos (`APP1`, `APP2`, `APP13`, `COM`) o EXIF con miles de entradas:
      hasta 67 MiB, así que sus segmentos no se limitan. WebP no se decodifica.

    Los coeficientes de un JPEG progresivo o de varias pasadas no se reducen con la escala: por
    eso se cuentan aparte y algunos se rechazan aunque no lleguen a `MAX_DECODED_PIXELS`.

    Con los topes de dimensiones y de bloques, los dos caminos del repositorio (medida de
    calidad y copia para el modelo) medidos igual el 23/12/2026 entre 40 y 120 millones de
    píxeles (PNG y JPEG secuencial o progresivo): el máximo admitido fue 546 MiB con
    86 millones, y 556 MiB (583 MB) si además el archivo pesa 12 MB. Ningún caso medido pasó de
    600 MB. La medida de calidad rechaza desde unos 86 millones (antes, si el JPEG es
    progresivo sin submuestreo de color).

    Pasadas medidas el 24/12/2026 con OpenCV 5.1.0, `imdecode` en color y máquina cargada. Con
    1 500 millones de píxeles por pasadas, la codificación aritmética con datos al azar costó
    6,6 s (15 millones de píxeles por 100 pasadas; 5,2 s con intervalo de reinicio), y Huffman
    hasta 1,6 s. Por eso `MAX_JPEG_SCAN_PIXELS` bajó a 1 200 millones (120 millones de píxeles
    por 10 pasadas). Con el tope actual, lo peor medido fue 6,5 s: aritmética secuencial, con
    pasadas de un solo canal y datos al azar; el caso anterior, a 12 millones por 100 pasadas,
    4,1 a 4,6 s. No es una cota: no se midió en la nube ni con todas las codificaciones. Un
    progresivo corriente de Pillow trae 10 pasadas (6 en grises, 18 en CMYK, que así se admite
    hasta unos 66 millones de píxeles).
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
    if header is not None and (
        header.scans > MAX_JPEG_SCANS
        or header.width * header.height * header.scans > MAX_JPEG_SCAN_PIXELS
    ):
        raise ValidationError("la imagen del documento tiene demasiadas pasadas", field="image")
    return header


def require_full_size(header: ImageHeader) -> None:
    """Rechaza lo que no se puede decodificar en color a tamaño completo.

    Para medir calidad no sirve otra cosa: reducir la escala, o decodificar en grises, da otra
    nitidez y podría aprobar lo que antes no se aprobaba.
    """
    if not _decode_bytes(header, channels=3):
        raise ValidationError("la imagen del documento es demasiado grande", field="image")


def _decode_bytes(header: ImageHeader, *, channels: int = 3, factor: int = 1) -> int:
    """Memoria estimada para decodificar; 0 si supera `MAX_DECODE_BYTES`.

    OpenCV mantiene dos copias del resultado; la primera coincide con los coeficientes.
    """
    width, height = -(-header.width // factor), -(-header.height // factor)
    copy = channels * width * height
    needed = header.metadata_bytes + copy + max(copy, header.coefficient_bytes)
    return needed if needed <= MAX_DECODE_BYTES else 0


def _png_header(data: bytes) -> ImageHeader:
    """Recorre todos los bloques leyendo longitud y tipo, sin descomprimir nada.

    Lo que sigue a `IEND` no se mira: libpng tampoco lo lee.
    """
    malformed = ValidationError("la imagen del documento es un PNG mal formado", field="image")
    if data[8:16] != b"\x00\x00\x00\x0dIHDR":
        raise malformed
    position, plain, compressed = 8, 0, 0
    while True:
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        end = position + 12 + length
        if end > len(data):  # Incluye el archivo sin `IEND`.
            raise malformed
        if kind == b"IEND":
            break
        if kind == b"acTL":
            raise ValidationError("la imagen del documento no puede ser animada", field="image")
        if kind == b"IHDR":
            if position != 8:
                raise malformed
        elif kind != b"IDAT":
            if kind not in _PNG_ALLOWED:
                raise ValidationError(
                    "la imagen del documento tiene un bloque PNG no admitido", field="image"
                )
            if _inflates(data, kind, position + 8, end - 4):
                compressed += length + 12
            else:
                plain += length + 12
            if compressed > MAX_PNG_COMPRESSED_BYTES or plain > MAX_PNG_PLAIN_BYTES:
                raise ValidationError(
                    "la imagen del documento tiene demasiados metadatos", field="image"
                )
        position = end
    return ImageHeader(
        int.from_bytes(data[16:20], "big"),
        int.from_bytes(data[20:24], "big"),
        metadata_bytes=compressed * _DEFLATE_MAX_RATIO,
    )


def _inflates(data: bytes, kind: bytes, start: int, end: int) -> bool:
    """El bloque lleva datos que libpng descomprime."""
    if kind != b"iTXt":
        return kind in (b"zTXt", b"iCCP")
    keyword_end = data.find(b"\x00", start, end)
    # La marca de compresión sigue a la palabra clave; sin ella se supone comprimido.
    return keyword_end < 0 or data[keyword_end + 1 : keyword_end + 2] != b"\x00"


def _jpeg_segments(data: bytes) -> Iterator[tuple[int, int]]:
    """Cada marcador y la posición que le sigue, como los recorre libjpeg.

    Los marcadores por debajo de `FFC0` y `FFD8` no llevan longitud: con intervalo de reinicio
    libjpeg los descarta sin saltar nada, y saltarlo ocultaría las pasadas que vienen detrás.
    Los demás se saltan por su longitud. Rechaza más de `MAX_JPEG_SEGMENTS`.
    """
    position, segments = 2, 0
    while match := _JPEG_MARKER.search(data, position):
        segments += 1
        if segments > MAX_JPEG_SEGMENTS:
            raise ValidationError(
                "la imagen del documento tiene demasiados segmentos", field="image"
            )
        marker, position = data[match.end() - 1], match.end()
        yield marker, position
        if marker >= 0xC0 and marker != 0xD8:
            position += max(int.from_bytes(data[position : position + 2], "big"), 2)


def _jpeg_header(data: bytes) -> ImageHeader | None:
    """Trama, primera pasada y número de pasadas de un JPEG."""
    frame: tuple[int, bytes] | None = None
    segments = _jpeg_segments(data)
    for marker, position in segments:
        segment = data[
            position + 2 : position + int.from_bytes(data[position : position + 2], "big")
        ]
        if marker in _JPEG_FRAMES:
            frame = marker, segment
        elif marker == 0xDA:  # Primera pasada.
            if frame is None or not segment:
                return None
            header = _jpeg_size(*frame, segment[0])
            # Secuencial de una sola pasada: libjpeg no lee ninguna más.
            if header is None or not header.coefficient_bytes:
                return header
            return replace(header, scans=_count_scans(segments))
        elif marker == 0xD9:
            return None
    return None


def _count_scans(segments: Iterator[tuple[int, int]]) -> int:
    """Pasadas, contando la primera, en los marcadores que la siguen hasta `FFD9`.

    Deja de contar al superar `MAX_JPEG_SCANS`.
    """
    scans = 1
    for marker, _ in segments:
        if marker == 0xD9:
            break
        if marker == 0xDA:
            scans += 1
            if scans > MAX_JPEG_SCANS:
                break
    return scans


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
