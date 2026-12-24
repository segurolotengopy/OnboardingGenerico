"""Lo que comparten `BedrockLlm` y `ClaudeOnVertexLlm` al leer un documento con un modelo.

La herramienta que se pide, la validación de la respuesta y la preparación de la imagen son las
mismas en las dos nubes; cada adaptador conserva su llamada, sus errores y su límite de tamaño.

No importa ningún SDK de nube. OpenCV se importa dentro de la función que reduce la imagen.
"""

from __future__ import annotations

import base64
import importlib
from collections.abc import Mapping, Sequence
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


def image_block(data: bytes, *, max_bytes: int) -> dict[str, Any]:
    """Bloque de imagen en base64, reducida si el archivo supera `max_bytes`."""
    media_type = image_type(data)
    if len(data) > max_bytes:
        # Solo cambia la copia que se envía: el OCR y el retrato usan el objeto guardado.
        data, media_type = reduce_image(data, max_bytes=max_bytes), "image/jpeg"
    encoded = base64.b64encode(data).decode("ascii")
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": encoded},
    }


def reduce_image(data: bytes, *, max_bytes: int) -> bytes:
    """Copia JPEG que cabe en `max_bytes`, ya girada según la orientación EXIF."""
    try:
        cv2 = importlib.import_module("cv2")
        numpy = importlib.import_module("numpy")
    except ImportError as exc:
        raise MissingDependencyError("opencv-python-headless", "aws-vision") from exc
    try:
        # `IMREAD_COLOR` aplica la orientación EXIF, que la copia ya no lleva.
        image = cv2.imdecode(numpy.frombuffer(data, dtype=numpy.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValidationError("la imagen del documento no se puede leer", field="image")
        height, width = image.shape[:2]
        for side, quality in REDUCTIONS:
            scale = min(1.0, side / max(height, width))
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
