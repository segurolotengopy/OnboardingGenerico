"""Adaptadores de GCP para OCR y LLM.

- **Document AI**: se usa el procesador **Enterprise Document OCR** genérico,
  no los procesadores de identidad. Estos últimos cubren solo EE. UU.
  (licencias de los 50 estados y D. C., pasaportes, proofing) y además tienen
  deprecaciones activas con apagado el **30 de junio de 2026**, incluida la
  licencia de conducir francesa. Hay paridad en la limitación con
  `AnalyzeID`: fuera de EE. UU. no sirve ninguno de los dos.
- **Claude en Vertex AI / Model Garden**: es el componente que **elimina** la
  brecha de cobertura documental, porque tiene paridad total con Bedrock. El
  diferenciador del producto queda portable.

Los dos leen la imagen con `ObjectStorage`, que verifica el inquilino y el `sha256`, y la envían
dentro de la petición: por el estado del orquestador solo viaja el `ObjectRef`.
"""

from __future__ import annotations

import base64
import importlib
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from ...config import Settings
from ...domain.value_objects import Confidence, ObjectRef, TenantId
from ...errors import (
    ConfigurationError,
    MissingDependencyError,
    ProviderContractViolationError,
    ProviderError,
    ProviderThrottledError,
    ProviderUnavailableError,
    TenantIsolationError,
    ValidationError,
)
from ...ports.llm import ExtractionResult, LlmPort, LlmUsage
from ...ports.object_storage import ObjectStorage
from ...ports.ocr import BoundingBox, OcrPort, OcrResult, TextBlock
from ..document_fields import field_confidence, session_of, sniff_image_type
from ._client import documentai_client, require
from .persistence import GcsObjectStorage

#: Tamaño máximo del archivo de imagen para Claude en Google Cloud. Google documenta 5 MB
#: (https://docs.cloud.google.com/vertex-ai/generative-ai/docs/partner-models/claude/use-claude)
#: y Anthropic 10 MB en base64 (https://platform.claude.com/docs/en/build-with-claude/vision);
#: se usa el menor. Consultadas el 23/12/2026.
MAX_IMAGE_BYTES = 5_000_000

#: Intentos para que una imagen mayor entre en el límite: lado mayor en píxeles y calidad JPEG.
_REDUCTIONS = ((4096, 92), (3072, 90), (2560, 85), (2048, 80), (1600, 75))

_TOOL_NAME = "emit_identity_claims"
_TOOL_INSTRUCTION = (
    f"Responda únicamente con una llamada a la herramienta {_TOOL_NAME}. Si no puede leer un "
    "campo obligatorio, envíelo como texto vacío; si no puede leer uno opcional, omítalo. No "
    "agregue campos."
)
#: Formas admitidas de `OG_VERTEX_LOCATION`.
_LOCATION_RE = re.compile(r"us|eu|global|[a-z]+-[a-z]+[1-9][0-9]?")
_JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
    "object": Mapping,
    "array": list,
}


class DocumentAiOcr(OcrPort):
    """OCR genérico con el procesador Enterprise Document OCR.

    Las cajas se entregan como en Textract: proporciones de 0 a 1 de la imagen original, con el
    origen arriba a la izquierda. Una línea sin una caja confiable se entrega con `box=None`, y
    el control del retrato la deriva a revisión.
    """

    __slots__ = ("_location", "_processor_id", "_settings", "_storage")

    PROVIDER_ID = "documentai_ocr"

    def __init__(
        self,
        settings: Settings,
        processor_id: str = "",
        location: str = "",
        storage: ObjectStorage | None = None,
    ) -> None:
        self._settings = settings
        self._processor_id = processor_id or settings.documentai_processor_id
        self._location = location or settings.documentai_location
        self._storage = storage or GcsObjectStorage(settings)

    def detect_text(
        self,
        tenant_id: TenantId,
        ref: ObjectRef,
        *,
        page: str = "FRONT",
        languages: Sequence[str] = (),
    ) -> OcrResult:
        if not self._processor_id:
            raise ConfigurationError(
                "no hay procesador de Document AI configurado",
                variable="OG_DOCUMENTAI_PROCESSOR_ID",
            )
        _require_scope(tenant_id, (ref,))
        data = self._storage.get(tenant_id, ref)
        mime_type = _image_type(data)
        name = (
            f"projects/{self._settings.gcp_project}/locations/{self._location}"
            f"/processors/{self._processor_id}"
        )
        client = documentai_client(self._location)
        try:
            response = client.process_document(
                request={"name": name, "raw_document": {"content": data, "mime_type": mime_type}}
            )
        except Exception as exc:
            raise _service_error(exc, "Document AI", self.PROVIDER_ID) from exc

        try:
            blocks = _line_blocks(response.document)
        except (AttributeError, TypeError, ValueError, ValidationError) as exc:
            # Sin encadenar la causa: su mensaje puede repetir texto del documento.
            raise ProviderContractViolationError(
                f"Document AI devolvió una respuesta inválida ({type(exc).__name__})",
                provider_id=self.PROVIDER_ID,
            ) from None
        return OcrResult(
            blocks=blocks,
            provider_id=self.PROVIDER_ID,
            page=page,
            language=languages[0] if languages else "und",
        )


class ClaudeOnVertexLlm(LlmPort):
    """Extracción estructurada con Claude en Vertex AI.

    La confianza por campo es la misma que en Bedrock: el valor que da el modelo se cruza con el
    texto del OCR (`document_fields.field_confidence`) y, sin respaldo, vale 0.

    El modelo y el punto de acceso salen de `Settings` (`OG_VERTEX_MODEL_ID`,
    `OG_VERTEX_LOCATION`) y se comprueban en la primera extracción, no al construir: los trabajos
    de purga y vencimiento usan el mismo contenedor y no dependen del modelo. La decisión vigente
    es `us`
    (multirregión de Estados Unidos); con `global` la imagen del documento puede procesarse
    fuera de Estados Unidos.

    **Diferencia con `BedrockLlm`:** allí todo error del servicio es reintentable. Aquí un
    rechazo definitivo (4xx) da `ProviderError`: repetir la misma petición a un modelo que no
    existe, no está habilitado o no admite la imagen no cambia el resultado.

    Sobre el *context caching* de Vertex: como en Bedrock, la reducción
    anunciada es de **coste**, no de tokens, y tiene mínimos por checkpoint.
    En tenants de bajo volumen puede salir neto negativo, así que se activa
    por tenant y no globalmente.
    """

    __slots__ = ("_location", "_model_id", "_settings", "_storage")

    PROVIDER_ID = "vertex_claude"

    def __init__(self, settings: Settings, storage: ObjectStorage | None = None) -> None:
        self._settings = settings
        self._model_id = settings.vertex_model_id
        self._location = settings.vertex_location
        self._storage = storage or GcsObjectStorage(settings)

    def extract_structured(
        self,
        tenant_id: TenantId,
        prompt: str,
        schema: Mapping[str, Any],
        image_refs: Sequence[ObjectRef] = (),
        *,
        template: str = "",
        enable_prompt_cache: bool = False,
    ) -> ExtractionResult:
        self._require_configuration()
        _require_scope(tenant_id, image_refs)
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for ref in image_refs:
            content.append(self._image_block(tenant_id, ref))
        # Va aparte del prompt, cuyo texto tras la primera línea es el del OCR.
        content.append({"type": "text", "text": _TOOL_INSTRUCTION})
        if enable_prompt_cache:
            content[0]["cache_control"] = {"type": "ephemeral"}

        module = require("anthropic", "anthropic[vertex]")
        try:
            client = module.AnthropicVertex(
                region=self._location, project_id=self._settings.gcp_project
            )
            response = client.messages.create(
                model=self._model_id,
                max_tokens=2048,
                messages=[{"role": "user", "content": content}],
                tools=[
                    {
                        "name": _TOOL_NAME,
                        "description": "Emite los campos de identidad extraídos del documento.",
                        "input_schema": dict(schema),
                    }
                ],
                # No se fuerza la herramienta: hay modelos que responden 400 si se fuerza.
                # https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools
                # (consultada el 23/12/2026).
                tool_choice={"type": "auto"},
            )
        except Exception as exc:
            raise _service_error(exc, "Vertex AI", self.PROVIDER_ID) from exc

        data = self._claims(response, schema)
        # Contrato con la aplicación: la primera línea del prompt es la instrucción y el resto
        # es el texto del OCR. Sin texto, ningún campo queda confirmado.
        confidences = field_confidence(data, schema, prompt.partition("\n")[2])
        usage = getattr(response, "usage", None)
        return ExtractionResult(
            data=data,
            confidence=Confidence(min(confidences.values(), default=0.0)),
            field_confidence=confidences,
            usage=LlmUsage(
                input_tokens=_tokens(usage, "input_tokens"),
                output_tokens=_tokens(usage, "output_tokens"),
                cached_input_tokens=_tokens(usage, "cache_read_input_tokens"),
                cache_write_tokens=_tokens(usage, "cache_creation_input_tokens"),
            ),
            provider_id=self.PROVIDER_ID,
            model_id=self._model_id,
        )

    def _claims(self, response: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
        """Entrada de la única llamada a la herramienta, completa y conforme al esquema.

        Cualquier otra cosa (texto libre, rechazo, respuesta cortada, otra herramienta, campos de
        más, de menos o de otro tipo) es un incumplimiento del proveedor y no llega a decidirse.
        """
        calls = [
            block
            for block in getattr(response, "content", None) or ()
            if getattr(block, "type", "") == "tool_use"
        ]
        if (
            len(calls) != 1
            or getattr(calls[0], "name", "") != _TOOL_NAME
            or getattr(response, "stop_reason", "") == "max_tokens"
            or not _conforms(getattr(calls[0], "input", None), schema)
        ):
            raise ProviderContractViolationError(
                "el modelo no emitió la herramienta esperada", provider_id=self.PROVIDER_ID
            )
        return dict(calls[0].input)

    def _require_configuration(self) -> None:
        if not self._model_id:
            raise ConfigurationError(
                "no hay modelo de Claude en Vertex AI configurado",
                variable="OG_VERTEX_MODEL_ID",
            )
        # El valor forma parte del nombre del servidor al que se envía la imagen.
        if not _LOCATION_RE.fullmatch(self._location):
            raise ConfigurationError(
                "OG_VERTEX_LOCATION admite `us`, `eu`, `global` o el nombre de una región",
                variable="OG_VERTEX_LOCATION",
            )

    def _image_block(self, tenant_id: TenantId, ref: ObjectRef) -> dict[str, Any]:
        data = self._storage.get(tenant_id, ref)
        media_type = _image_type(data)
        if len(data) > MAX_IMAGE_BYTES:
            # Solo cambia la copia que se envía: el OCR y el retrato usan el objeto guardado.
            data, media_type = _reduce(data), "image/jpeg"
        encoded = base64.b64encode(data).decode("ascii")
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": encoded},
        }


def _require_scope(tenant_id: TenantId, refs: Sequence[ObjectRef]) -> None:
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


def _image_type(data: bytes) -> str:
    """Tipo de la imagen según su contenido; la extensión y lo declarado no cuentan."""
    media_type = sniff_image_type(data)
    if not media_type.startswith("image/"):
        raise ValidationError("la imagen del documento no es JPEG ni PNG", field="image")
    return media_type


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


def _reduce(data: bytes) -> bytes:
    """Copia JPEG que cabe en `MAX_IMAGE_BYTES`, ya girada según la orientación EXIF."""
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
        for side, quality in _REDUCTIONS:
            scale = min(1.0, side / max(height, width))
            resized = cv2.resize(
                image,
                (max(1, round(width * scale)), max(1, round(height * scale))),
                interpolation=cv2.INTER_AREA,
            )
            done, buffer = cv2.imencode(".jpg", resized, [cv2.IMWRITE_JPEG_QUALITY, quality])
            encoded: bytes = buffer.tobytes() if done else b""
            if 0 < len(encoded) <= MAX_IMAGE_BYTES:
                return encoded
    except cv2.error:
        # Sin encadenar la causa: su mensaje puede describir el contenido.
        raise ValidationError("la imagen del documento no se puede leer", field="image") from None
    raise ValidationError("la imagen del documento es demasiado grande", field="image")


def _service_error(exc: Exception, service: str, provider_id: str) -> ProviderError:
    """Traduce el error del SDK por su estado HTTP (`status_code` o `code`).

    Sin estado (red, tiempo agotado) se trata como transitorio. El mensaje del SDK no se copia.
    """
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status == 429:
        return ProviderThrottledError(
            f"{service} limitó la tasa de peticiones", provider_id=provider_id
        )
    if isinstance(status, int) and 400 <= status < 500 and status not in (408, 409):
        return ProviderError(f"{service} rechazó la petición", provider_id=provider_id)
    return ProviderUnavailableError(f"{service} no respondió", provider_id=provider_id)


def _line_blocks(document: Any) -> tuple[TextBlock, ...]:
    """Líneas del documento, en el orden de lectura de Document AI."""
    pages = list(document.pages)
    blocks: list[TextBlock] = []
    for page in pages:
        # Con `transforms`, las cajas son de la imagen enderezada por el servicio y no de la
        # original. Con varias páginas, tampoco se sabe a cuál corresponde cada caja.
        same_image = len(pages) == 1 and not list(page.transforms)
        for line in page.lines:
            text = "".join(
                document.text[int(segment.start_index) : int(segment.end_index)]
                for segment in line.layout.text_anchor.text_segments
            )
            blocks.append(
                TextBlock(
                    text=text.replace("\n", " ").strip(),
                    confidence=Confidence(float(line.layout.confidence)),
                    box=_box(line.layout.bounding_poly) if same_image else None,
                    block_type="LINE",
                )
            )
    return tuple(blocks)


def _box(polygon: Any) -> BoundingBox | None:
    """Caja envolvente de los vértices normalizados; `None` si no es confiable."""
    vertices = list(polygon.normalized_vertices)
    xs = [float(vertex.x) for vertex in vertices]
    ys = [float(vertex.y) for vertex in vertices]
    if not vertices or not all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in (*xs, *ys)):
        return None
    width, height = max(xs) - min(xs), max(ys) - min(ys)
    if width <= 0.0 or height <= 0.0:
        return None
    return BoundingBox(left=min(xs), top=min(ys), width=width, height=height)


def _tokens(usage: Any, name: str) -> int:
    return int(getattr(usage, name, 0) or 0)


__all__ = ["ClaudeOnVertexLlm", "DocumentAiOcr"]
