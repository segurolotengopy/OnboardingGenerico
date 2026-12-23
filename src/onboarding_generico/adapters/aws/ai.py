"""Adaptadores de AWS para OCR, LLM, liveness y comparación facial.

Tres advertencias que este módulo respeta y que conviene no perder:

1. **`AnalyzeID` cubre esencialmente EE. UU.** (licencias de los 50 estados y
   D. C., pasaportes, proofing). No sirve para LATAM. Por eso el adaptador de
   OCR usa `DetectDocumentText` genérico y la semántica la aporta el LLM.
2. **Prompt caching**: el "hasta 90 %" es reducción de **coste**, no de
   tokens; los tokens se siguen contando y se facturan con descuento. El
   "hasta 85 %" de latencia es un techo de marketing. Hay mínimos por
   checkpoint (1.024–4.096 tokens), máximo 4 checkpoints por petición y TTL
   de 5 minutos (1 hora opcional en algunos modelos). En tenants de bajo
   volumen puede salir **neto negativo**.
3. **Memoria de Lambda**: el rango real es 128 MB – 10.240 MB. No existe
   requisito de memoria ligado a AVX-512; la documentación de Lambda solo
   cubre AVX2 y `arm64` usa NEON.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import math
import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ...config import Settings
from ...domain.enums import ArtifactSlot
from ...domain.value_objects import Confidence, ObjectRef, SessionId, TenantId
from ...errors import (
    ConfigurationError,
    ProviderContractViolationError,
    ProviderThrottledError,
    ProviderUnavailableError,
    ValidationError,
)
from ...ports.face_match import FaceMatchPort, FaceMatchResult
from ...ports.liveness import LivenessPort, LivenessResult, LivenessSession
from ...ports.llm import ExtractionResult, LlmPort, LlmUsage
from ...ports.object_storage import ObjectStorage
from ...ports.ocr import BoundingBox, OcrPort, OcrResult, TextBlock
from ._client import client
from .persistence import S3ObjectStorage

#: Campos que el modelo deduce del diseño del documento en vez de transcribirlos: no se
#: pueden cruzar contra el texto del OCR.
_INFERRED_FIELDS = frozenset({"document_type"})

#: Etiquetas impresas que acompañan a los campos de catálogo corto. Sin etiqueta conocida,
#: un valor de catálogo o de un solo carácter no se da nunca por confirmado.
_SHORT_FIELD_LABELS = {"sex": frozenset({"sexo", "sex", "genero"})}

#: Campos que deben coincidir con una sola palabra impresa, sin unir varias.
_SINGLE_WORD_FIELDS = frozenset({"id_number"})


class TextractOcr(OcrPort):
    """OCR genérico con `DetectDocumentText`.

    Se usa la operación genérica y **no** `AnalyzeID`: este último está
    limitado a documentos estadounidenses y devolvería campos vacíos para un
    INE, una CI boliviana o una CI paraguaya.
    """

    __slots__ = ("_settings",)

    PROVIDER_ID = "textract_ocr"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def detect_text(
        self,
        tenant_id: TenantId,
        ref: ObjectRef,
        *,
        page: str = "FRONT",
        languages: Sequence[str] = (),
    ) -> OcrResult:
        try:
            response = client("textract", self._settings.region).detect_document_text(
                Document={"S3Object": {"Bucket": ref.bucket, "Name": ref.key}}
            )
        except Exception as exc:
            raise ProviderUnavailableError(
                "Textract no respondió", provider_id=self.PROVIDER_ID
            ) from exc

        blocks: list[TextBlock] = []
        for raw in response.get("Blocks", []):
            if raw.get("BlockType") != "LINE":
                continue
            geometry = raw.get("Geometry", {}).get("BoundingBox", {})
            blocks.append(
                TextBlock(
                    text=str(raw.get("Text", "")),
                    confidence=Confidence(float(raw.get("Confidence", 0.0)) / 100.0),
                    box=BoundingBox(
                        left=float(geometry.get("Left", 0.0)),
                        top=float(geometry.get("Top", 0.0)),
                        width=float(geometry.get("Width", 0.0)),
                        height=float(geometry.get("Height", 0.0)),
                    ),
                    block_type="LINE",
                )
            )
        return OcrResult(
            blocks=tuple(blocks),
            provider_id=self.PROVIDER_ID,
            page=page,
            language=languages[0] if languages else "und",
        )


class BedrockLlm(LlmPort):
    """Extracción estructurada con Claude en Amazon Bedrock.

    Este es el componente que elimina la brecha de cobertura documental fuera
    de EE. UU.: tiene paridad total con Vertex AI en GCP, de modo que el
    diferenciador del producto es portable.
    """

    __slots__ = ("_model_id", "_settings", "_storage")

    PROVIDER_ID = "bedrock_claude"

    def __init__(
        self, settings: Settings, model_id: str = "", storage: ObjectStorage | None = None
    ) -> None:
        self._settings = settings
        self._model_id = model_id or "anthropic.claude-sonnet-4-5-v1:0"
        self._storage = storage or S3ObjectStorage(settings)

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
        import json

        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for ref in image_refs:
            # El binario se lee aquí, dentro del adaptador, y se envía en base64: la API de
            # mensajes de Claude en Bedrock solo documenta ese tipo de origen. Por el estado
            # del orquestador sigue viajando únicamente el `ObjectRef`.
            content.append(self._image_block(tenant_id, ref))
        body: dict[str, Any] = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 2048,
            "messages": [{"role": "user", "content": content}],
            "tools": [
                {
                    "name": "emit_identity_claims",
                    "description": "Emite los campos de identidad extraídos del documento.",
                    "input_schema": dict(schema),
                }
            ],
            "tool_choice": {"type": "tool", "name": "emit_identity_claims"},
        }
        if enable_prompt_cache:
            # Máximo 4 checkpoints por petición; el mínimo por checkpoint es de
            # 1.024–4.096 tokens según el modelo. Por debajo, no se cachea nada
            # y solo se paga el sobrecoste de escritura de caché.
            content[0]["cache_control"] = {"type": "ephemeral"}

        try:
            response = client("bedrock-runtime", self._settings.region).invoke_model(
                modelId=self._model_id, body=json.dumps(body)
            )
        except Exception as exc:
            raise ProviderUnavailableError(
                "Bedrock no respondió", provider_id=self.PROVIDER_ID
            ) from exc

        payload = json.loads(response["body"].read())
        tool_use = next(
            (block for block in payload.get("content", []) if block.get("type") == "tool_use"), None
        )
        if tool_use is None:
            raise ProviderContractViolationError(
                "el modelo no emitió la herramienta esperada", provider_id=self.PROVIDER_ID
            )
        usage = payload.get("usage", {})
        data = dict(tool_use.get("input", {}))
        # Contrato con la aplicación: la primera línea del prompt es la instrucción y el resto
        # es el texto del OCR. Sin texto, ningún campo queda confirmado.
        field_confidence = self._field_confidence(data, schema, prompt.partition("\n")[2])
        return ExtractionResult(
            data=data,
            confidence=Confidence(min(field_confidence.values(), default=0.0)),
            field_confidence=field_confidence,
            usage=LlmUsage(
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                cached_input_tokens=int(usage.get("cache_read_input_tokens", 0)),
                cache_write_tokens=int(usage.get("cache_creation_input_tokens", 0)),
            ),
            provider_id=self.PROVIDER_ID,
            model_id=self._model_id,
        )

    def _image_block(self, tenant_id: TenantId, ref: ObjectRef) -> dict[str, Any]:
        data = self._storage.get(tenant_id, ref)
        media_type = _sniff_image_type(data)
        if not media_type.startswith("image/"):
            raise ValidationError("la imagen del documento no es JPEG ni PNG", field="image")
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": base64.b64encode(data).decode("ascii"),
            },
        }

    def _field_confidence(
        self, data: Mapping[str, Any], schema: Mapping[str, Any], ocr_text: str
    ) -> dict[str, float]:
        """Confianza por campo, cruzando lo que leyó el modelo con el texto del OCR.

        El modelo no emite una confianza calibrada por campo, así que no se le pide: un valor
        impreso según el OCR vale 1,0 y el resto vale 0,0, de modo que la aplicación lo derive
        a revisión. Se ignoran diferencias de mayúsculas, diacríticos, espacios y separadores,
        siempre sobre palabras completas. Los números y las fechas no se arman uniendo líneas,
        el número de documento debe ser una sola palabra y los campos de catálogo corto (sexo)
        exigen su etiqueta al lado. Un campo obligatorio sin valor también vale 0,0.

        **Límite conocido:** el cruce confirma que el valor está impreso, no en qué campo lo
        está, y un texto impreso por un atacante también confirma. Sin MRZ no hay otro control
        automático.
        """
        lines = ocr_text.splitlines()
        properties = schema.get("properties", {})
        confidences: dict[str, float] = {}
        for name in dict.fromkeys([*data, *schema.get("required", ())]):
            if name in _INFERRED_FIELDS:
                continue
            value = str(data.get(name) or "")
            rules = properties.get(name, {})
            if rules.get("format") == "date":
                found = _date_in(lines, value)
            elif "enum" in rules or len("".join(_words(value))) == 1:
                found = _labelled_in(lines, _SHORT_FIELD_LABELS.get(name, frozenset()), value)
            elif name in _SINGLE_WORD_FIELDS:
                found = "".join(_words(value)) in _words(ocr_text)
            else:
                found = _value_in(lines, value)
            confidences[name] = 1.0 if found else 0.0
        return confidences


def _plain(text: str) -> str:
    """Texto sin mayúsculas ni diacríticos."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _words(text: str) -> list[str]:
    """Palabras separadas por espacios o puntuación de etiqueta, sin separadores internos.

    Un punto o un guion dentro de un número no lo parte: `1.234.567-8` es una sola palabra.
    """
    chunks = re.split(r"[\s:;,<|()]+", _plain(text))
    return [word for chunk in chunks if (word := re.sub(r"[\W_]+", "", chunk))]


def _parts(text: str) -> list[str]:
    """Grupos de letras o dígitos: aquí cualquier separador parte (fechas y etiquetas)."""
    return re.findall(r"[^\W_]+", _plain(text))


def _value_in(lines: Sequence[str], value: str) -> bool:
    """`True` si el valor coincide con una secuencia de palabras completas del texto.

    Un valor sin dígitos puede ocupar varias líneas (apellidos); uno con dígitos, no.
    """
    target = "".join(_words(value))
    if not target:
        return False
    if any(char.isdigit() for char in target):
        groups = [_words(line) for line in lines]
    else:
        groups = [[word for line in lines for word in _words(line)]]
    for words in groups:
        for start in range(len(words)):
            joined = ""
            for word in words[start:]:
                joined += word
                if joined == target:
                    return True
                if not target.startswith(joined):
                    break
    return False


def _labelled_in(lines: Sequence[str], labels: frozenset[str], value: str) -> bool:
    """`True` si el valor está junto a su etiqueta: en la misma línea o solo en la siguiente."""
    target = _parts(value)
    if len(target) != 1:
        return False
    previous: list[str] = []
    for line in lines:
        parts = _parts(line)
        if parts == target and previous and set(previous) <= labels:
            return True
        if any(a in labels and b == target[0] for a, b in itertools.pairwise(parts)):
            return True
        previous = parts
    return False


def _date_in(lines: Sequence[str], value: str) -> bool:
    """Busca una fecha ISO, dentro de una línea, como día-mes-año o año-mes-día.

    No se acepta mes-día-año: daría por buena una fecha con día y mes invertidos.
    """
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    day, month, year = parsed.day, parsed.month, parsed.year
    compact = {f"{day:02}{month:02}{year}", f"{year}{month:02}{day:02}"}
    for line in lines:
        parts = _parts(line)
        if compact & set(parts):
            return True
        for window in zip(parts, parts[1:], parts[2:], strict=False):
            if not all(part.isdecimal() for part in window):
                continue
            first, second, third = window
            numbers = (int(first), int(second), int(third))
            if (len(third) == 4 and numbers == (day, month, year)) or (
                len(first) == 4 and numbers == (year, month, day)
            ):
                return True
    return False


#: Vigencia real del `SessionId` de Face Liveness: 3 minutos (documentación de AWS).
REKOGNITION_SESSION_TTL_SECONDS = 180

#: Reto que la plataforma exige: movimiento del rostro con luces de colores.
REKOGNITION_CHALLENGE_TYPE = "FaceMovementAndLightChallenge"

#: Nivel PAD **declarado por AWS**, no medido ni verificado por esta plataforma. Procede de la
#: FAQ de Amazon Rekognition Face Liveness y de la carta de confirmación de iBeta del 2023-10-19
#: (ISO/IEC 30107-3, Nivel 2, para una aplicación y un dispositivo concretos; índice de cartas en
#: https://www.ibeta.com/iso-30107-3-presentation-attack-detection-confirmation-letters/).
#: No acredita protección frente a ataques de inyección ni equivale a una certificación propia
#: (ADR-0017). La fecha y el prefijo hacen visible en cada evidencia que es una cita de terceros.
REKOGNITION_DECLARED_PAD_LEVEL = "aws-declared:iBeta-PAD-L2@2023-10-19"

#: Estados en los que la prueba no se evaluó y, por tanto, puede repetirse.
_REKOGNITION_RETRYABLE_STATUSES = frozenset({"CREATED", "IN_PROGRESS", "EXPIRED"})

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _sniff_image_type(data: bytes) -> str:
    """Tipo de contenido por bytes mágicos; lo que no sea JPEG ni PNG queda como binario."""
    if data.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if data.startswith(_PNG_MAGIC):
        return "image/png"
    return "application/octet-stream"


class RekognitionLiveness(LivenessPort):
    """Face Liveness de Amazon Rekognition.

    **Excepción temporal al ADR-0009** (ADR-0017): solo AWS, mientras no haya un SaaS
    certificado. **Este adaptador no tiene equivalente en GCP.** Su parte de cliente es un SDK
    de frontend: portarlo a GCP no es trabajo de infraestructura, es trabajo de app móvil o web.

    La foto de referencia se recibe como bytes y se guarda en el almacén propio, cifrada con la
    clave de la plataforma (no se usa `OutputConfig`, que dejaría imágenes en un bucket aparte).
    AWS no informa de inyección por sesión: el resultado dice «no evaluada».
    """

    __slots__ = ("_settings", "_storage")

    PROVIDER_ID = "rekognition_liveness"

    def __init__(self, settings: Settings, storage: ObjectStorage) -> None:
        if not settings.storage_kms_key_arn.startswith("arn:"):
            raise ConfigurationError(
                "falta OG_STORAGE_KMS_KEY_ARN con el ARN de la clave de la plataforma",
                variable="OG_STORAGE_KMS_KEY_ARN",
            )
        self._settings = settings
        self._storage = storage

    def create_session(self, tenant_id: TenantId, *, ttl_seconds: int = 300) -> LivenessSession:
        response = client("rekognition", self._settings.region).create_face_liveness_session(
            KmsKeyId=self._settings.storage_kms_key_arn,
            Settings={
                # Sin imágenes de auditoría ni `OutputConfig`: la única imagen que se conserva
                # es la de referencia, guardada por este adaptador.
                "AuditImagesLimit": 0,
                "ChallengePreferences": [{"Type": REKOGNITION_CHALLENGE_TYPE}],
            },
            # Reutilizar el token devuelve la MISMA sesión: debe ser único por llamada
            # (1 a 64 caracteres, `^[a-zA-Z0-9-_]+$`).
            ClientRequestToken=uuid.uuid4().hex,
        )
        session_id = str(response["SessionId"])
        return LivenessSession(
            provider_session_id=session_id,
            # El token del cliente lo emite el SDK de frontend contra esta
            # sesión; el backend solo entrega el identificador.
            client_token=session_id,
            expires_in_seconds=min(ttl_seconds, REKOGNITION_SESSION_TTL_SECONDS),
            provider_id=self.PROVIDER_ID,
        )

    def get_result(
        self,
        tenant_id: TenantId,
        provider_session_id: str,
        *,
        session_id: SessionId,
        threshold: float = 0.90,
    ) -> LivenessResult:
        response = client("rekognition", self._settings.region).get_face_liveness_session_results(
            SessionId=provider_session_id
        )
        status = str(response.get("Status", "unknown"))
        confidence = float(response.get("Confidence", 0.0)) / 100.0
        challenge_info = response.get("Challenge") or {}
        challenge_type = str(challenge_info.get("Type", "unknown"))
        challenge = f"{challenge_type}@{challenge_info.get('Version', 'unknown')}"
        reference = (response.get("ReferenceImage") or {}).get("Bytes")
        passed = (
            status == "SUCCEEDED"
            and confidence >= threshold
            and challenge_type == REKOGNITION_CHALLENGE_TYPE
            and isinstance(reference, (bytes, bytearray))
            and len(reference) > 0
        )
        # Se puede repetir si la prueba no llegó a evaluarse (creada, en curso o vencida) o si la
        # persona ya la había superado y solo faltó la foto. No se repite tras un puntaje bajo,
        # un reto distinto ni `FAILED` (AWS no documenta su significado: se elige lo conservador).
        retry_allowed = not passed and (
            status in _REKOGNITION_RETRYABLE_STATUSES
            or (
                status == "SUCCEEDED"
                and confidence >= threshold
                and challenge_type == REKOGNITION_CHALLENGE_TYPE
            )
        )
        audited: ObjectRef | None = None
        if passed:
            data = bytes(reference)  # type: ignore[arg-type]
            if len(data) > self._settings.max_artifact_bytes:
                raise ProviderContractViolationError(
                    "la foto de referencia del proveedor supera el tamaño máximo admitido",
                    provider_id=self.PROVIDER_ID,
                    max_bytes=self._settings.max_artifact_bytes,
                )
            # Nombre único por prueba de vida: dos intentos de la misma sesión no se pisan ni se
            # borran entre sí. Sigue bajo `sessions/{id}/`, que es lo que borra la purga. Va el
            # hash porque en Rekognition el identificador es también el token del cliente.
            attempt = hashlib.sha256(provider_session_id.encode()).hexdigest()[:16]
            audited = self._storage.put(
                tenant_id,
                f"sessions/{session_id.value}/{ArtifactSlot.LIVENESS_REFERENCE}-{attempt}",
                data,
                content_type=_sniff_image_type(data),
            )
        return LivenessResult(
            score=confidence,
            threshold=threshold,
            passed=passed,
            injection_detected=False,
            audited_image=audited,
            provider_id=self.PROVIDER_ID,
            pad_level=REKOGNITION_DECLARED_PAD_LEVEL,
            injection_reported=False,
            provider_status=status,
            challenge=challenge,
            retry_allowed=retry_allowed,
        )


_REKOGNITION_THROTTLING_CODES = frozenset(
    {"ThrottlingException", "ProvisionedThroughputExceededException"}
)


class RekognitionFaceMatch(FaceMatchPort):
    """Comparación facial 1:1 con `CompareFaces` de Amazon Rekognition.

    Las imágenes van por referencia a S3, nunca como bytes. El depósito de cada una se
    resuelve por su clave, con la misma regla que `S3ObjectStorage`: **no** se usa
    `ref.bucket`.

    `CompareFaces` toma el rostro **mayor** de su imagen de origen y enumera todos los de la
    imagen destino, así que:

    * **Contra el anverso del documento** (una llamada): el documento va como origen de la
      llamada y la foto de la prueba de vida como destino. Decide el retrato principal (un
      retrato «fantasma» más chico no se compara) y en la foto de la prueba de vida debe
      haber exactamente un rostro.
    * **Entre dos capturas faciales** (hasta dos llamadas): solo hay coincidencia con un
      rostro en cada una; si la primera llamada daría coincidencia, se repite invertida.

    La calidad informada es la nitidez que devuelve el servicio, llevada a [0, 1]. Del rostro
    de la imagen de origen el servicio no la informa: queda en 0.
    """

    __slots__ = ("_settings", "_storage")

    PROVIDER_ID = "rekognition_compare_faces"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._storage = S3ObjectStorage(settings)

    def compare(
        self,
        tenant_id: TenantId,
        reference: ObjectRef,
        candidate: ObjectRef,
        *,
        threshold: float = 0.82,
    ) -> FaceMatchResult:
        # Con 0 o menos, un resultado sin rostro contaría como coincidencia.
        if not 0.0 < threshold <= 1.0:
            raise ConfigurationError(
                "el umbral de comparación facial debe ser mayor que 0 y no superar 1",
                variable="OG_FACE_MATCH_MIN_SIMILARITY",
            )
        first = self._s3_object(tenant_id, reference)
        second = self._s3_object(tenant_id, candidate)
        quality_reference = quality_candidate = 0.0
        if _is_document_front(candidate):
            similarity, quality_reference = self._single_face(second, first)
        elif _is_document_front(reference):
            similarity, quality_candidate = self._single_face(first, second)
        else:
            similarity, quality_candidate = self._single_face(first, second)
            if similarity is not None and similarity >= threshold:
                reverse, quality_reference = self._single_face(second, first)
                similarity = None if reverse is None else min(similarity, reverse)
        return FaceMatchResult(
            similarity=similarity or 0.0,
            threshold=threshold,
            matched=similarity is not None and similarity >= threshold,
            provider_id=self.PROVIDER_ID,
            quality_reference=quality_reference,
            quality_candidate=quality_candidate,
        )

    def assess_quality(self, tenant_id: TenantId, ref: ObjectRef) -> float:
        """Nitidez del rostro (imagen comparada consigo misma); 0 si no hay exactamente uno."""
        image = self._s3_object(tenant_id, ref)
        return self._single_face(image, image)[1]

    def _s3_object(self, tenant_id: TenantId, ref: ObjectRef) -> dict[str, Any]:
        self._storage._require_scope(tenant_id, ref.key)
        return {"S3Object": {"Bucket": self._storage._bucket_for_key(ref.key), "Name": ref.key}}

    def _single_face(
        self, source: Mapping[str, Any], target: Mapping[str, Any]
    ) -> tuple[float | None, float]:
        """`(similitud, calidad)` del único rostro del destino.

        La similitud es `None` si el destino no tiene exactamente un rostro o si el servicio
        no lo devolvió como coincidencia.
        """
        try:
            response = client("rekognition", self._settings.region).compare_faces(
                SourceImage=source,
                TargetImage=target,
                # Con 0 el servicio devuelve la similitud aunque sea baja: la aplicación la
                # necesita para distinguir la banda gris.
                SimilarityThreshold=0,
            )
        except Exception as exc:
            error = getattr(exc, "response", None) or {}
            if str(error.get("Error", {}).get("Code", "")) in _REKOGNITION_THROTTLING_CODES:
                raise ProviderThrottledError(
                    "Rekognition limitó la tasa de peticiones", provider_id=self.PROVIDER_ID
                ) from exc
            # Incluye `InvalidParameterException`: AWS la usa cuando no detecta rostros, pero
            # no documenta un mensaje que la distinga de otros parámetros inválidos. Es un
            # fallo técnico (libera el intento), no un rechazo de la persona.
            raise ProviderUnavailableError(
                "Rekognition no pudo comparar las imágenes", provider_id=self.PROVIDER_ID
            ) from exc

        matches = response.get("FaceMatches") or []
        unmatched = response.get("UnmatchedFaces") or []
        if len(matches) != 1 or unmatched:
            return None, 0.0
        similarity = matches[0].get("Similarity")
        if not _is_percentage(similarity):
            raise ProviderContractViolationError(
                "Rekognition devolvió una similitud inválida", provider_id=self.PROVIDER_ID
            )
        sharpness = ((matches[0].get("Face") or {}).get("Quality") or {}).get("Sharpness")
        quality = float(str(sharpness)) / 100.0 if _is_percentage(sharpness) else 0.0
        return similarity / 100.0, quality


def _is_document_front(ref: ObjectRef) -> bool:
    """`True` si la clave es la del anverso del documento (mismo criterio que el depósito)."""
    slot = ref.key.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0]
    return slot == str(ArtifactSlot.DOC_FRONT)


def _is_percentage(value: Any) -> bool:
    """Número finito entre 0 y 100."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 100
    )


__all__ = ["BedrockLlm", "RekognitionFaceMatch", "RekognitionLiveness", "TextractOcr"]
