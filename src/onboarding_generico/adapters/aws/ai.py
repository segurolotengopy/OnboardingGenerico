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
import math
import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ...config import Settings
from ...domain.enums import ArtifactSlot
from ...domain.value_objects import Confidence, ObjectRef, SessionId, TenantId
from ...errors import (
    ConfigurationError,
    IntegrityError,
    ObjectNotFoundError,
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

#: Valores de sexo que un documento o un formulario pueden traer impresos.
_SEX_WORDS = frozenset(
    {"m", "f", "x", "masculino", "femenino", "hombre", "mujer", "male", "female"}
)

#: Forma de fecha: un token así no confirma un número de documento.
_DATE_SHAPE = re.compile(r"\d{1,2}[./-]\d{1,2}[./-](\d{2}|\d{4})|\d{4}[./-]\d{1,2}[./-]\d{1,2}")

#: Campos que deben coincidir tal cual con un token impreso: ni se unen ni se les quitan
#: separadores.
_SINGLE_TOKEN_FIELDS = frozenset({"id_number"})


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
        siempre sobre palabras completas. Los números y las fechas no se arman uniendo líneas.
        El número de documento debe ser igual a un token impreso, con sus mismos separadores, y
        que no tenga forma de fecha. Los campos de catálogo corto (sexo) exigen que tras su
        etiqueta haya un único valor reconocible: con más de una opción impresa valen 0,0. Un
        campo obligatorio sin valor también vale 0,0.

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
            elif name in _SINGLE_TOKEN_FIELDS:
                found = _token_in(ocr_text, value)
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


def _token_in(text: str, value: str) -> bool:
    """`True` si el valor es, completo y con sus separadores, un token que no es una fecha."""
    tokens = {token.strip(".-/#*") for token in re.split(r"[\s:;,<|()]+", _plain(text))}
    target = _plain(value).strip()
    return bool(target) and not _DATE_SHAPE.fullmatch(target) and target in tokens


def _labelled_in(lines: Sequence[str], labels: frozenset[str], value: str) -> bool:
    """`True` si tras cada etiqueta hay un único valor reconocible y es el buscado.

    El valor se lee en la línea de la etiqueta o, si ahí no hay nada más, solo en la
    siguiente. Dos o más valores impresos (`M/F`, `M o F`, casillas) no permiten saber cuál
    es el dato.
    """
    target = _parts(value)
    if len(target) != 1:
        return False
    rows = [parts for line in lines if (parts := _parts(line))]
    results: list[bool] = []
    for index, parts in enumerate(rows):
        positions = [i for i, part in enumerate(parts) if part in labels]
        if not positions:
            continue
        rest = parts[positions[-1] + 1 :]
        following = index + 1
        if not rest:
            rest = rows[following] if following < len(rows) else []
            if rest != target:
                results.append(False)
                continue
            following += 1
            if following < len(rows) and set(rows[following]) <= _SEX_WORDS:
                results.append(False)
                continue
            results.append(True)
            continue
        results.append([part for part in rest if part in _SEX_WORDS] == target)
    return bool(results) and all(results)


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


@dataclass(frozen=True, slots=True)
class DocumentFace:
    """Un rostro hallado en la imagen del documento.

    La caja viene tal como la informa el servicio: proporciones de la imagen (ya orientada
    según su EXIF), que en un rostro cortado por el borde pueden salir apenas de [0, 1].
    `similarity` es `None` si el servicio no lo devolvió como coincidencia.
    """

    box: BoundingBox
    similarity: float | None


@dataclass(frozen=True, slots=True)
class DocumentFaceMatchResult(FaceMatchResult):
    """Resultado con la señal de revisión que el puerto todavía no tiene.

    `partial_match` es `True` si algún rostro del documento coincide con la persona viva y
    otro no: no es un rechazo limpio y debe verlo una persona. `target_faces` sirve para
    comprobar dónde está cada rostro; no va a registros ni a la auditoría.
    """

    partial_match: bool = False
    target_faces: tuple[DocumentFace, ...] = ()

    def audit_summary(self) -> dict[str, object]:
        return {**FaceMatchResult.audit_summary(self), "partial_match": self.partial_match}


class RekognitionFaceMatch(FaceMatchPort):
    """Comparación facial con `CompareFaces` de Amazon Rekognition.

    Compara la foto verificada de la prueba de vida con **todos** los rostros del anverso del
    documento, en una sola llamada: la foto de la prueba de vida va como origen (el servicio
    toma su rostro mayor) y el documento como destino. Solo hay coincidencia si el documento
    tiene al menos un rostro y todos alcanzan el umbral. La similitud informada es la menor.

    **Límites conocidos:**

    * El rostro propio junto al documento de otra persona **sí da coincidencia** si el
      retrato del documento está tapado o no se detecta: el servicio ve un solo rostro, el
      propio. Aquí no se comprueba que el rostro esté dentro del documento; ese control lo
      agrega otro trabajo en curso (decisión del titular del 23/12/2026).
    * Con dos personas en la foto de la prueba de vida, cuenta solo el rostro mayor.
    * El servicio compara hasta 100 rostros de la imagen del documento.
    * Los retratos «fantasma», si puntúan bajo el umbral, aumentan las revisiones.

    Las imágenes van por referencia a S3, nunca como bytes. El depósito de cada una se
    resuelve por su clave, con la misma regla que `S3ObjectStorage`: **no** se usa
    `ref.bucket`. Para que nadie pueda sustituirlas, se descarga la versión vigente, se
    comprueba su SHA-256 contra `ref.sha256` y se compara **esa** versión.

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
    ) -> DocumentFaceMatchResult:
        """Exige la foto de prueba de vida y el anverso de una misma sesión, en cualquier orden."""
        # Con 0 o menos, un resultado sin rostro contaría como coincidencia.
        if not 0.0 < threshold <= 1.0:
            raise ConfigurationError(
                "el umbral de comparación facial debe ser mayor que 0 y no superar 1",
                variable="OG_FACE_MATCH_MIN_SIMILARITY",
            )
        slots = (_slot_of(reference), _slot_of(candidate))
        expected = {str(ArtifactSlot.LIVENESS_REFERENCE), str(ArtifactSlot.DOC_FRONT)}
        if set(slots) != expected:
            raise ValidationError(
                "la comparación facial exige la foto de la prueba de vida y el anverso",
                field="face_match",
            )
        for ref in (reference, candidate):
            self._storage._require_scope(tenant_id, ref.key)
        session = _session_of(reference)
        if not session or session != _session_of(candidate):
            raise ValidationError(
                "las dos imágenes deben ser de la misma sesión", field="face_match"
            )
        liveness_first = slots[0] == str(ArtifactSlot.LIVENESS_REFERENCE)
        liveness, document = (reference, candidate) if liveness_first else (candidate, reference)
        faces, unmatched = self._compare_faces(
            self._s3_object(tenant_id, liveness), self._s3_object(tenant_id, document)
        )
        similarities = [similarity for similarity, _, _ in faces] + [0.0] * len(unmatched)
        lowest = min(similarities, default=0.0)
        matched = bool(similarities) and not unmatched and lowest >= threshold
        quality = min((sharpness for _, sharpness, _ in faces), default=0.0)
        return DocumentFaceMatchResult(
            similarity=lowest,
            threshold=threshold,
            matched=matched,
            provider_id=self.PROVIDER_ID,
            quality_reference=0.0 if liveness_first else quality,
            quality_candidate=quality if liveness_first else 0.0,
            partial_match=not matched and any(value >= threshold for value in similarities),
            target_faces=tuple(
                [DocumentFace(box, similarity) for similarity, _, box in faces]
                + [DocumentFace(box, None) for box in unmatched]
            ),
        )

    def assess_quality(self, tenant_id: TenantId, ref: ObjectRef) -> float:
        """Nitidez del rostro (imagen comparada consigo misma); 0 si no hay exactamente uno."""
        image = self._s3_object(tenant_id, ref)
        faces, unmatched = self._compare_faces(image, image)
        return faces[0][1] if len(faces) == 1 and not unmatched else 0.0

    def _s3_object(self, tenant_id: TenantId, ref: ObjectRef) -> dict[str, Any]:
        """Referencia a la versión del objeto cuyo contenido coincide con `ref.sha256`."""
        self._storage._require_scope(tenant_id, ref.key)
        bucket = self._storage._bucket_for_key(ref.key)
        # Fuera del `try`: si falta el SDK debe verse `MissingDependencyError`, no «no existe».
        s3 = client("s3", self._settings.region)
        try:
            version = str(s3.head_object(Bucket=bucket, Key=ref.key).get("VersionId") or "")
            data = (
                s3.get_object(Bucket=bucket, Key=ref.key, VersionId=version)["Body"].read()
                if version not in ("", "null")
                else None
            )
        except Exception as exc:
            raise ObjectNotFoundError("el objeto no existe", key=ref.key) from exc
        if data is None:
            raise IntegrityError("el objeto no tiene una versión que fijar", key=ref.key)
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise IntegrityError(
                "el sha256 del objeto no coincide con el declarado (invariante I6)", key=ref.key
            )
        return {"S3Object": {"Bucket": bucket, "Name": ref.key, "Version": version}}

    def _compare_faces(
        self, source: Mapping[str, Any], target: Mapping[str, Any]
    ) -> tuple[list[tuple[float, float, BoundingBox]], list[BoundingBox]]:
        """`(similitud, nitidez, caja)` de las coincidencias y cajas de las demás."""
        rekognition = client("rekognition", self._settings.region)
        try:
            response = rekognition.compare_faces(
                SourceImage=source,
                TargetImage=target,
                # Con 0, `FaceMatches` trae los rostros del destino con su similitud, por baja
                # que sea; el umbral se aplica aquí a cada uno.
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

        matches = self._face_list(response, "FaceMatches")
        unmatched = self._face_list(response, "UnmatchedFaces")
        return (
            [self._matched_face(match) for match in matches],
            [self._box(face) for face in unmatched],
        )

    def _face_list(self, response: Any, name: str) -> list[Mapping[str, Any]]:
        faces = response.get(name) if isinstance(response, Mapping) else None
        if not isinstance(faces, list) or not all(isinstance(face, Mapping) for face in faces):
            raise self._broken_contract()
        return faces

    def _matched_face(self, match: Mapping[str, Any]) -> tuple[float, float, BoundingBox]:
        similarity = match.get("Similarity")
        face = match.get("Face")
        quality = face.get("Quality", {}) if isinstance(face, Mapping) else None
        if not _is_percentage(similarity) or not isinstance(quality, Mapping):
            raise self._broken_contract()
        sharpness = quality.get("Sharpness", 0.0)
        return (
            float(str(similarity)) / 100.0,
            float(str(sharpness)) / 100.0 if _is_percentage(sharpness) else 0.0,
            self._box(face),
        )

    def _box(self, face: Any) -> BoundingBox:
        box = face.get("BoundingBox") if isinstance(face, Mapping) else None
        sides = (
            [box.get(name) for name in ("Left", "Top", "Width", "Height")]
            if isinstance(box, Mapping)
            else []
        )
        if not sides or not all(
            isinstance(side, (int, float)) and math.isfinite(side) for side in sides
        ):
            raise self._broken_contract()
        left, top, width, height = (float(str(side)) for side in sides)
        return BoundingBox(left=left, top=top, width=width, height=height)

    def _broken_contract(self) -> ProviderContractViolationError:
        return ProviderContractViolationError(
            "Rekognition devolvió una respuesta inválida", provider_id=self.PROVIDER_ID
        )


def _slot_of(ref: ObjectRef) -> str:
    """Ranura según el último segmento de la clave (mismo criterio que el depósito)."""
    return ref.key.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0]


def _session_of(ref: ObjectRef) -> str:
    """Sesión de una clave `tenants/<t>/sessions/<s>/<ranura>`; vacía si no tiene esa forma."""
    parts = ref.key.split("/")
    if len(parts) != 5 or parts[0] != "tenants" or parts[2] != "sessions":
        return ""
    return parts[3]


def _is_percentage(value: Any) -> bool:
    """Número finito entre 0 y 100."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value <= 100
    )


__all__ = [
    "BedrockLlm",
    "DocumentFace",
    "DocumentFaceMatchResult",
    "RekognitionFaceMatch",
    "RekognitionLiveness",
    "TextractOcr",
]
