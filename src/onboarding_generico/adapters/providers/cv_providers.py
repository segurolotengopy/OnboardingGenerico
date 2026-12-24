"""Proveedores de visión por computador: alineación, biometría facial y OCR local.

**Notas de licencia — leerlas antes de desplegar.**

- `fbieberly/document_warp` y `joellijo32/Document-Scanner-using-OpenCV` son
  **MIT** y sirven como código de referencia para la rectificación (hoy no se
  rectifica: solo se mide la calidad).
  `YegorCherov/document-scanner` **no tiene licencia**: todos los derechos
  reservados, no se usa.
- OpenCV se distribuye bajo **Apache-2.0** (versión 4.5.0 en adelante).
- **InsightFace**: el código es permisivo, pero los **pesos `buffalo_l`
  arrastran restricciones de uso no comercial independientes de la licencia
  del código**. Hay que licenciar los pesos aparte o entrenar propios.
- **TruFor**: los pesos también tienen restricción de uso no comercial.
- `minivision-ai/Silent-Face-Anti-Spoofing` es **Apache-2.0**, pero su modelo
  es de 2020 y **no se usa para liveness en producción**: PAD con modelos
  abiertos en un flujo KYC es riesgo regulatorio, no solo técnico.
- Tesseract es **Apache-2.0** y `pytesseract` **Apache-2.0**, pero el binario
  de Tesseract debe estar instalado en la imagen.

Todas las dependencias pesadas (`cv2`, `onnxruntime`, `numpy`, `pytesseract`)
se importan **dentro de los métodos**: importar este módulo no exige ninguna.

Nota de dimensionado: la memoria de una función Lambda va de **128 MB a
10.240 MB**. No existe requisito ligado a AVX-512 —la documentación de Lambda
solo cubre AVX2 y `arm64` usa NEON—, así que el dimensionado se decide por el
tamaño real del modelo y de la imagen, no por instrucciones vectoriales.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ...domain.value_objects import Confidence, ObjectRef, TenantId
from ...errors import MissingDependencyError, ValidationError
from ...ports.face_match import FaceMatchPort, FaceMatchResult
from ...ports.imaging import (
    AlignmentResult,
    DocumentAlignmentPort,
    ForgeryDetectionPort,
    ForgeryResult,
)
from ...ports.ocr import OcrPort, OcrResult, TextBlock
from ..document_model import read_header, require_full_size

EXTRA_CV: str = "cv"


def _require(module_name: str, package_name: str, extra: str = EXTRA_CV) -> Any:
    import importlib

    try:
        return importlib.import_module(module_name)
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise MissingDependencyError(package_name, extra) from exc


class OpenCvAlignment(DocumentAlignmentPort):
    """Medida de calidad de captura con OpenCV, **sin enderezar** la imagen.

    No busca el documento ni corrige la perspectiva: devuelve la misma
    referencia junto con la nitidez (varianza del laplaciano), el reflejo
    (proporción de píxeles saturados) y la resolución (lado menor de la foto).
    `detected=True` significa solo que la imagen se pudo leer. El encuadre se
    mide por la resolución de la foto completa: no se sabe qué parte de ella
    ocupa el documento.

    Solo lee PNG y JPEG, y mira la cabecera antes de decodificar (`document_model.read_header`):
    una imagen que no se puede decodificar en color a tamaño completo, o con metadatos que
    inflan la memoria, se rechaza con `ValidationError`. Las tres medidas no dependen de la
    orientación EXIF, que no se aplica.

    Necesita el almacén para leer la imagen, porque el puerto entrega una
    referencia y no los bytes.
    """

    __slots__ = ("_storage",)

    PROVIDER_ID = "opencv_alignment"

    def __init__(self, storage: Any = None) -> None:
        self._storage = storage

    def align(self, tenant_id: TenantId, ref: ObjectRef, *, page: str = "FRONT") -> AlignmentResult:
        cv2 = _require("cv2", "opencv-python-headless")
        numpy = _require("numpy", "numpy")

        if self._storage is None:
            raise MissingDependencyError("object_storage", "core")
        raw = self._storage.get(tenant_id, ref)
        header = read_header(raw)
        image = None
        if header is not None:
            require_full_size(header)
            buffer = numpy.frombuffer(raw, dtype=numpy.uint8)
            image = cv2.imdecode(buffer, cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        if image is None:
            return AlignmentResult(aligned=ref, detected=False, provider_id=self.PROVIDER_ID)

        shortest = int(min(image.shape[:2]))
        grey = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        del image  # La copia en color ya no hace falta y ocupa lo que más.
        # `CV_16S` contiene el laplaciano exacto de 8 bits en la cuarta parte que `CV_64F`, y
        # `meanStdDev` no crea copias intermedias: el valor es la misma varianza.
        deviation = cv2.meanStdDev(cv2.Laplacian(grey, cv2.CV_16S))[1]
        sharpness = float(deviation[0][0]) ** 2
        glare = float((grey > 245).sum()) / float(grey.size)
        return AlignmentResult(
            aligned=ref,
            detected=True,
            sharpness=_normalize_sharpness(sharpness),
            glare=glare,
            resolution_px=shortest,
            provider_id=self.PROVIDER_ID,
        )


class InsightFaceMatch(FaceMatchPort):
    """Comparación facial 1:1 con InsightFace sobre ONNX Runtime.

    **No apto para uso comercial** con los pesos `buffalo_l`: no debe elegirse
    por defecto. En AWS se usa `RekognitionFaceMatch`.

    Umbrales de referencia (SP 800-63A-4, operación 1:1): FMR objetivo
    ≤ 1:10.000 y FNMR objetivo ≤ 1:100. El umbral de similitud se calibra por
    población: un umbral tomado de un benchmark ajeno produce tasas reales
    distintas de las declaradas.

    **Los pesos `buffalo_l` tienen restricción de uso no comercial** que es
    independiente de la licencia del código. Verificar la licencia de los
    pesos antes de desplegar.
    """

    __slots__ = ("_model_path", "_session", "_storage")

    PROVIDER_ID = "insightface_match"

    def __init__(self, storage: Any = None, model_path: str = "") -> None:
        self._storage = storage
        self._model_path = model_path
        self._session: Any = None

    def _load(self) -> Any:
        if self._session is not None:
            return self._session
        onnxruntime = _require("onnxruntime", "onnxruntime")
        if not self._model_path:
            raise MissingDependencyError("modelo de reconocimiento facial", EXTRA_CV)
        self._session = onnxruntime.InferenceSession(
            self._model_path, providers=["CPUExecutionProvider"]
        )
        return self._session

    def compare(
        self,
        tenant_id: TenantId,
        reference: ObjectRef,
        candidate: ObjectRef,
        *,
        threshold: float = 0.82,
    ) -> FaceMatchResult:
        numpy = _require("numpy", "numpy")
        session = self._load()
        left = self._embed(session, numpy, tenant_id, reference)
        right = self._embed(session, numpy, tenant_id, candidate)
        similarity = float(
            numpy.dot(left, right) / (numpy.linalg.norm(left) * numpy.linalg.norm(right))
        )
        # El coseno vive en [-1, 1] y el umbral del dominio en [0, 1].
        normalized = (similarity + 1.0) / 2.0
        return FaceMatchResult(
            similarity=normalized,
            threshold=threshold,
            matched=normalized >= threshold,
            provider_id=self.PROVIDER_ID,
            model_version=self._model_path.rsplit("/", 1)[-1] or "unknown",
            quality_reference=self.assess_quality(tenant_id, reference),
            quality_candidate=self.assess_quality(tenant_id, candidate),
        )

    def _embed(self, session: Any, numpy: Any, tenant_id: TenantId, ref: ObjectRef) -> Any:
        cv2 = _require("cv2", "opencv-python-headless")
        raw = self._storage.get(tenant_id, ref)
        header = read_header(raw)
        if header is None:
            raise ValidationError("la imagen del documento no se puede leer", field="image")
        require_full_size(header)
        image = cv2.imdecode(numpy.frombuffer(raw, dtype=numpy.uint8), cv2.IMREAD_COLOR)
        resized = cv2.resize(image, (112, 112))
        tensor = ((resized.astype("float32") - 127.5) / 128.0).transpose(2, 0, 1)[None, ...]
        outputs = session.run(None, {session.get_inputs()[0].name: tensor})
        return numpy.asarray(outputs[0][0])

    def assess_quality(self, tenant_id: TenantId, ref: ObjectRef) -> float:
        raise NotImplementedError(
            "Falta decidir el conjunto de métricas de calidad facial y su ponderación. "
            "ISO/IEC 39794-5 define atributos (pose, iluminación, oclusión, nitidez, resolución "
            "interpupilar) pero no una fórmula única de calidad; el peso relativo de cada uno "
            "depende del modelo de comparación que se use después, así que la calibración es una "
            "decisión conjunta de producto y de riesgo."
        )


class TruForForgery(ForgeryDetectionPort):
    """Detección de manipulación documental.

    **Los pesos de TruFor tienen restricción de uso no comercial**, igual que
    los de InsightFace. Alternativa sin esa restricción: análisis clásico
    (nivel de error de compresión, discontinuidades de ruido, coherencia de
    metadatos EXIF), con menor sensibilidad pero sin problema de licencia.
    """

    __slots__ = ("_model_path", "_storage")

    PROVIDER_ID = "trufor_forgery"

    def __init__(self, storage: Any = None, model_path: str = "") -> None:
        self._storage = storage
        self._model_path = model_path

    def analyze(
        self, tenant_id: TenantId, ref: ObjectRef, *, threshold: float = 0.30
    ) -> ForgeryResult:
        raise NotImplementedError(
            "Falta decidir el modelo de detección y, con él, su licencia. Con pesos de TruFor hay "
            "restricción de uso no comercial que bloquea el despliegue del producto; con análisis "
            "clásico (ELA, ruido, EXIF) no hay restricción pero la sensibilidad cae y el umbral de "
            "derivación a revisión humana tiene que subir. Es una decisión de producto y legal, no "
            "de implementación."
        )


class TesseractOcr(OcrPort):
    """OCR local con Tesseract.

    Licencia: Tesseract y `pytesseract` son **Apache-2.0**, pero el binario de
    Tesseract debe estar en la imagen del contenedor. Se usa como último
    recurso de la cadena de reserva: su precisión sobre documentos de
    identidad con fondos de seguridad es sensiblemente peor que la de los
    servicios gestionados, y por eso no es proveedor primario.

    Solo lee PNG y JPEG, con los mismos controles de cabecera que `OpenCvAlignment`, antes de
    que Pillow abra la imagen.
    """

    __slots__ = ("_languages", "_storage")

    PROVIDER_ID = "tesseract_ocr"

    def __init__(self, storage: Any = None, languages: str = "spa+eng") -> None:
        self._storage = storage
        self._languages = languages

    def detect_text(
        self,
        tenant_id: TenantId,
        ref: ObjectRef,
        *,
        page: str = "FRONT",
        languages: Sequence[str] = (),
    ) -> OcrResult:
        pytesseract = _require("pytesseract", "pytesseract")
        pillow = _require("PIL.Image", "pillow")
        import io

        raw = self._storage.get(tenant_id, ref)
        header = read_header(raw)
        if header is None:
            raise ValidationError("la imagen del documento no se puede leer", field="image")
        require_full_size(header)
        image = pillow.open(io.BytesIO(raw), formats=("JPEG", "PNG"))
        data = pytesseract.image_to_data(
            image,
            lang="+".join(languages) if languages else self._languages,
            output_type=pytesseract.Output.DICT,
        )
        blocks: list[TextBlock] = []
        for index, text in enumerate(data.get("text", [])):
            stripped = str(text).strip()
            if not stripped:
                continue
            confidence = float(data["conf"][index])
            if confidence < 0:
                continue
            blocks.append(
                TextBlock(
                    text=stripped, confidence=Confidence(confidence / 100.0), block_type="WORD"
                )
            )
        return OcrResult(
            blocks=tuple(blocks),
            provider_id=self.PROVIDER_ID,
            page=page,
            language=self._languages,
            warnings=("proveedor de último recurso: precisión inferior a la de los gestionados",),
        )


def _normalize_sharpness(laplacian_variance: float) -> float:
    """Lleva la varianza del laplaciano al intervalo [0, 1].

    El divisor de 500 es el valor por encima del cual, en pruebas internas
    sobre capturas de móvil, la nitidez deja de limitar al OCR. Es un
    parámetro de calibración, no una constante universal.
    """
    return min(1.0, laplacian_variance / 500.0)


__all__ = [
    "EXTRA_CV",
    "InsightFaceMatch",
    "OpenCvAlignment",
    "TesseractOcr",
    "TruForForgery",
]
