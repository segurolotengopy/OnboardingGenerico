"""`DocumentAiOcr` y `ClaudeOnVertexLlm` con dobles de los clientes (sin red)."""

from __future__ import annotations

import base64
import hashlib
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from image_headers import jpeg_bytes, png_bytes

from onboarding_generico.adapters import document_model
from onboarding_generico.adapters.gcp import ai
from onboarding_generico.adapters.gcp.ai import ClaudeOnVertexLlm, DocumentAiOcr
from onboarding_generico.adapters.providers.local_mrz import LocalMrzReader
from onboarding_generico.application.submit_document import IDENTITY_SCHEMA
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.document_region import (
    DocumentFaceCheck,
    check_faces,
    locate_text_area,
)
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    ConfigurationError,
    IntegrityError,
    MissingDependencyError,
    ProviderContractViolationError,
    ProviderError,
    ProviderThrottledError,
    ProviderUnavailableError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.ports.ocr import BoundingBox

TENANT = TenantId("acme")
SETTINGS = Settings(
    gcp_project="proyecto-de-prueba",
    region="us-central1",
    documentai_processor_id="proc-1",
    documentai_location="us",
    vertex_model_id="modelo-de-prueba",
)
JPEG = jpeg_bytes(1200, 800)
PNG = png_bytes(4, 4)

# Datos inventados para la prueba: no corresponden a ninguna persona.
OCR_TEXT = (
    "NOMBRES: MARIA JOSE\nAPELLIDOS PEREZ LOPEZ\nN° 1.234.567-8\nNACIMIENTO 05/03/1990\nSEXO F"
)
CLAIMS = {
    "first_name": "Maria Jose",
    "last_name": "Perez Lopez",
    "id_number": "1.234.567-8",
    "birth_date": "1990-03-05",
    "sex": "F",
}


def _ref(key: str, data: bytes = JPEG, content_type: str = "image/jpeg") -> ObjectRef:
    return ObjectRef.build(
        scheme="gs",
        bucket="b",
        key=key,
        sha256=hashlib.sha256(data).hexdigest(),
        content_type=content_type,
    )


FRONT = _ref("tenants/acme/sessions/s/DOC_FRONT-ab")


class _Storage:
    """Verifica inquilino y `sha256`, como `GcsObjectStorage.get`."""

    def __init__(self, data: bytes = JPEG) -> None:
        self.data = data

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        if not ref.key.startswith(f"tenants/{tenant_id.value}/"):
            raise TenantIsolationError("fuera de alcance")
        if hashlib.sha256(self.data).hexdigest() != ref.sha256:
            raise IntegrityError("sha256 distinto")
        return self.data


class _ServiceError(Exception):
    """Como `APIStatusError` (`status_code`) o `GoogleAPICallError` (`code`)."""

    def __init__(self, attribute: str, status: int) -> None:
        super().__init__("detalle del proveedor")
        setattr(self, attribute, status)


ERRORS = [
    (429, ProviderThrottledError, True),
    (408, ProviderUnavailableError, True),
    (500, ProviderUnavailableError, True),
    (503, ProviderUnavailableError, True),
    (529, ProviderUnavailableError, True),
    (400, ProviderError, False),
    (403, ProviderError, False),
    (404, ProviderError, False),
]


# ---------------------------------------------------------------------------- Claude en Vertex


class _FakeAnthropic:
    def __init__(self, content: Any, error: Exception | None = None) -> None:
        self.content, self.error = content, error
        self.stop_reason: str | None = "tool_use"
        self.clients: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.messages = self
        self.AnthropicVertex = self.build

    def build(self, **kwargs: Any) -> _FakeAnthropic:
        self.clients.append(kwargs)
        return self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(
            content=self.content,
            stop_reason=self.stop_reason,
            usage=SimpleNamespace(input_tokens=10, output_tokens=2),
        )


def _tool(data: Any, name: str = "emit_identity_claims") -> list[Any]:
    return [SimpleNamespace(type="tool_use", name=name, input=data)]


def _llm(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeAnthropic, data: bytes = JPEG
) -> ClaudeOnVertexLlm:
    monkeypatch.setattr(ai, "require", lambda module, package: fake)
    return ClaudeOnVertexLlm(SETTINGS, storage=_Storage(data))  # type: ignore[arg-type]


def _extract(llm: ClaudeOnVertexLlm, *refs: ObjectRef, text: str = OCR_TEXT) -> Any:
    return llm.extract_structured(
        TENANT, f"Extraiga los campos.\n{text}", IDENTITY_SCHEMA, image_refs=refs
    )


@pytest.mark.parametrize(("data", "media_type"), [(JPEG, "image/jpeg"), (PNG, "image/png")])
def test_the_image_type_comes_from_the_content(
    monkeypatch: pytest.MonkeyPatch, data: bytes, media_type: str
) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    lying = _ref("tenants/acme/sessions/s/DOC_FRONT.gif", data, "image/gif")
    result = _extract(_llm(monkeypatch, fake, data), lying)
    assert fake.calls[0]["messages"][0]["content"][1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64.b64encode(data).decode(),
        },
    }
    assert "gs://" not in str(fake.calls[0])
    assert fake.clients == [{"region": "us", "project_id": "proyecto-de-prueba"}]
    assert fake.calls[0]["model"] == result.model_id == "modelo-de-prueba"
    assert result.usage.input_tokens == 10


@pytest.mark.parametrize("data", [b"%PDF-", b"GIF89a"])
def test_an_unsupported_image_is_not_sent(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    llm = _llm(monkeypatch, fake, data)
    with pytest.raises(ValidationError):
        _extract(llm, _ref(FRONT.key, data))
    assert fake.calls == []


@pytest.mark.parametrize(
    ("refs", "error"),
    [
        ((_ref("tenants/otro/sessions/s/DOC_FRONT"),), TenantIsolationError),
        ((FRONT, _ref("tenants/acme/sessions/t/DOC_BACK")), ValidationError),
        ((_ref("tenants/acme/specs/x"),), ValidationError),
        ((_ref("tenants/acme/sessions/../x"),), ValidationError),
    ],
)
def test_a_reference_out_of_scope_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    refs: tuple[ObjectRef, ...],
    error: type[Exception],
) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    with pytest.raises(error):
        _extract(_llm(monkeypatch, fake), *refs)
    assert fake.calls == []


def test_an_invented_field_gets_no_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAnthropic(_tool({**CLAIMS, "nationality": "BOL"}))
    result = _extract(_llm(monkeypatch, fake), FRONT)
    assert result.field_confidence["first_name"] == result.field_confidence["id_number"] == 1.0
    assert result.field_confidence["nationality"] == 0.0
    assert result.min_field_confidence == float(result.confidence) == 0.0


def test_without_ocr_text_nothing_is_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _extract(_llm(monkeypatch, _FakeAnthropic(_tool(CLAIMS))), FRONT, text="")
    assert set(result.field_confidence.values()) == {0.0}


def test_the_tool_is_requested_but_not_forced(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    _extract(_llm(monkeypatch, fake), FRONT)
    assert fake.calls[0]["tool_choice"] == {"type": "auto"}
    content = fake.calls[0]["messages"][0]["content"]
    assert "emit_identity_claims" in content[-1]["text"]
    assert content[0]["text"] == f"Extraiga los campos.\n{OCR_TEXT}"


def test_text_around_the_tool_block_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    content = [SimpleNamespace(type="text", text='{"first_name": "Otro"}'), *_tool(CLAIMS)]
    result = _extract(_llm(monkeypatch, _FakeAnthropic(content)), FRONT)
    assert result.data == CLAIMS


@pytest.mark.parametrize(
    "content",
    [
        [],
        None,
        [SimpleNamespace(type="text", text='Claro: {"first_name": "Maria"} listo')],
        _tool(None),
        _tool("{"),
        _tool([1]),
        _tool(CLAIMS, name="otra"),
        _tool(CLAIMS) * 2,
        _tool({k: v for k, v in CLAIMS.items() if k != "birth_date"}),
        _tool({**CLAIMS, "place_of_birth": "x"}),
        _tool({**CLAIMS, "id_number": 1234567}),
        _tool({**CLAIMS, "first_name": None}),
        _tool({**CLAIMS, "sex": "Z"}),
    ],
)
def test_a_malformed_answer_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, content: Any
) -> None:
    with pytest.raises(ProviderContractViolationError):
        _extract(_llm(monkeypatch, _FakeAnthropic(content)), FRONT)


@pytest.mark.parametrize(
    "stop_reason",
    ["max_tokens", "refusal", "model_context_window_exceeded", "end_turn", "desconocido", None],
)
def test_only_a_tool_use_stop_reason_is_accepted(
    monkeypatch: pytest.MonkeyPatch, stop_reason: str | None
) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    fake.stop_reason = stop_reason
    with pytest.raises(ProviderContractViolationError):
        _extract(_llm(monkeypatch, fake), FRONT)


@pytest.mark.parametrize(("status", "error", "retryable"), ERRORS)
def test_vertex_errors(
    monkeypatch: pytest.MonkeyPatch, status: int, error: type[ProviderError], retryable: bool
) -> None:
    fake = _FakeAnthropic([], _ServiceError("status_code", status))
    with pytest.raises(error) as caught:
        _extract(_llm(monkeypatch, fake), FRONT)
    assert type(caught.value) is error and caught.value.retryable is retryable
    assert "detalle del proveedor" not in str(caught.value.to_dict())


def test_a_network_error_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeAnthropic([], TimeoutError())
    with pytest.raises(ProviderUnavailableError):
        _extract(_llm(monkeypatch, fake), FRONT)


def test_without_model_the_first_extraction_fails() -> None:
    llm = ClaudeOnVertexLlm(Settings(), storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError) as caught:
        _extract(llm, FRONT)
    assert caught.value.details["variable"] == "OG_VERTEX_MODEL_ID"


def test_there_is_no_default_model() -> None:
    assert load_settings({}).vertex_model_id == ""


def _configured(location: str) -> ClaudeOnVertexLlm:
    settings = load_settings({"OG_VERTEX_MODEL_ID": "m", "OG_VERTEX_LOCATION": location})
    return ClaudeOnVertexLlm(settings, storage=_Storage())  # type: ignore[arg-type]


def test_the_location_is_us_by_default_and_has_a_closed_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert load_settings({}).vertex_location == "us"
    fake = _FakeAnthropic(_tool(CLAIMS))
    monkeypatch.setattr(ai, "require", lambda module, package: fake)
    for value in ("us", "eu", "global", "us-east5", "europe-west1", "asia-southeast1"):
        _extract(_configured(value), FRONT)
    assert len(fake.calls) == 6
    for value in ("US", "uk", "us-east5.example.com", "us/x", "evil.test/", "us-east"):
        with pytest.raises(ConfigurationError):
            _extract(_configured(value), FRONT)
    assert len(fake.calls) == 6


def test_a_missing_sdk_names_the_gcp_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(module: str, package: str) -> Any:
        raise MissingDependencyError(package, "gcp")

    monkeypatch.setattr(ai, "require", _missing)
    llm = ClaudeOnVertexLlm(SETTINGS, storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(MissingDependencyError) as caught:
        _extract(llm, FRONT)
    assert caught.value.details["extra"] == "gcp"


# ------------------------------------------------------------------------------- Document AI


def _vertices(left: float, top: float, right: float, bottom: float) -> list[Any]:
    return [
        SimpleNamespace(x=x, y=y)
        for x, y in ((left, top), (right, top), (right, bottom), (left, bottom))
    ]


def _document(
    lines: list[tuple[str, list[Any]]], *, transforms: tuple[Any, ...] = (), confidence: float = 0.9
) -> Any:
    text, page_lines = "", []
    for content, vertices in lines:
        start = len(text)
        text += content + "\n"
        page_lines.append(
            SimpleNamespace(
                layout=SimpleNamespace(
                    text_anchor=SimpleNamespace(
                        text_segments=[SimpleNamespace(start_index=start, end_index=len(text))]
                    ),
                    bounding_poly=SimpleNamespace(normalized_vertices=vertices),
                    confidence=confidence,
                )
            )
        )
    return SimpleNamespace(
        text=text, pages=[SimpleNamespace(lines=page_lines, transforms=list(transforms))]
    )


class _FakeDocumentAi:
    def __init__(self, document: Any = None, error: Exception | None = None) -> None:
        self.document, self.error = document, error
        self.requests: list[dict[str, Any]] = []

    def process_document(self, *, request: dict[str, Any]) -> Any:
        self.requests.append(request)
        if self.error:
            raise self.error
        return SimpleNamespace(document=self.document)


def _ocr(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeDocumentAi, data: bytes = JPEG
) -> DocumentAiOcr:
    monkeypatch.setattr(ai, "documentai_client", lambda location: fake)
    return DocumentAiOcr(SETTINGS, storage=_Storage(data))  # type: ignore[arg-type]


def test_the_ocr_uses_the_configured_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDocumentAi(_document([("HOLA", _vertices(0.1, 0.2, 0.5, 0.25))]))
    lying = _ref("tenants/acme/sessions/s/DOC_FRONT.jpg", PNG, "image/jpeg")
    result = _ocr(monkeypatch, fake, PNG).detect_text(TENANT, lying)
    assert fake.requests == [
        {
            "name": "projects/proyecto-de-prueba/locations/us/processors/proc-1",
            "raw_document": {"content": PNG, "mime_type": "image/png"},
        }
    ]
    block = result.blocks[0]
    assert (block.text, block.block_type, float(block.confidence)) == ("HOLA", "LINE", 0.9)
    assert block.box is not None
    assert (block.box.left, block.box.top) == (0.1, 0.2)
    assert (block.box.width, block.box.height) == pytest.approx((0.4, 0.05))


def test_without_processor_the_error_is_explicit() -> None:
    ocr = DocumentAiOcr(Settings(), storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        ocr.detect_text(TENANT, FRONT)


def test_the_ocr_rejects_other_tenants_and_other_files(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeDocumentAi()
    with pytest.raises(TenantIsolationError):
        _ocr(monkeypatch, fake).detect_text(TENANT, _ref("tenants/otro/sessions/s/DOC_FRONT"))
    with pytest.raises(ValidationError):
        _ocr(monkeypatch, fake, b"%PDF-").detect_text(TENANT, _ref(FRONT.key, b"%PDF-"))
    assert fake.requests == []


LINES = [
    ("N 1234567", (0.10, 0.20, 0.40, 0.25)),
    ("MARIA PEREZ", (0.10, 0.30, 0.50, 0.35)),
    ("05/03/1990", (0.10, 0.40, 0.40, 0.45)),
]
FIELDS = {
    "id_number": "1234567",
    "first_name": "Maria",
    "last_name": "Perez",
    "birth_date": "1990-03-05",
}


def _face_check(result: Any) -> DocumentFaceCheck:
    area = locate_text_area([(block.text, block.box) for block in result.blocks], FIELDS)
    return check_faces(area, (BoundingBox(left=0.55, top=0.22, width=0.15, height=0.2),))


def test_good_geometry_reaches_the_portrait_check(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [(text, _vertices(*box)) for text, box in LINES]
    result = _ocr(monkeypatch, _FakeDocumentAi(_document(lines))).detect_text(TENANT, FRONT)
    assert _face_check(result) is DocumentFaceCheck.INSIDE


@pytest.mark.parametrize(
    "vertices",
    [
        [],
        _vertices(0.1, 0.2, 1.2, 0.25),
        _vertices(-0.1, 0.2, 0.4, 0.25),
        _vertices(float("nan"), 0.2, 0.4, 0.25),
        _vertices(0.1, 0.2, 0.1, 0.25),
    ],
)
def test_bad_or_missing_geometry_ends_in_review(
    monkeypatch: pytest.MonkeyPatch, vertices: list[Any]
) -> None:
    lines = [(LINES[0][0], vertices)] + [(t, _vertices(*box)) for t, box in LINES[1:]]
    result = _ocr(monkeypatch, _FakeDocumentAi(_document(lines))).detect_text(TENANT, FRONT)
    assert result.blocks[0].box is None
    assert _face_check(result) is DocumentFaceCheck.NO_GEOMETRY


def test_a_straightened_page_has_no_geometry(monkeypatch: pytest.MonkeyPatch) -> None:
    lines = [(text, _vertices(*box)) for text, box in LINES]
    fake = _FakeDocumentAi(_document(lines, transforms=(SimpleNamespace(rows=2),)))
    result = _ocr(monkeypatch, fake).detect_text(TENANT, FRONT)
    assert [block.box for block in result.blocks] == [None, None, None]
    assert _face_check(result) is DocumentFaceCheck.NO_GEOMETRY


@pytest.mark.parametrize(
    "document",
    [
        SimpleNamespace(),
        _document([("X", [])], confidence=7.0),
        _document([("X", [])], confidence=float("nan")),
    ],
)
def test_a_malformed_ocr_answer_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, document: Any
) -> None:
    with pytest.raises(ProviderContractViolationError):
        _ocr(monkeypatch, _FakeDocumentAi(document)).detect_text(TENANT, FRONT)


@pytest.mark.parametrize(("status", "error", "retryable"), ERRORS)
def test_document_ai_errors(
    monkeypatch: pytest.MonkeyPatch, status: int, error: type[ProviderError], retryable: bool
) -> None:
    fake = _FakeDocumentAi(error=_ServiceError("code", status))
    with pytest.raises(error) as caught:
        _ocr(monkeypatch, fake).detect_text(TENANT, FRONT)
    assert type(caught.value) is error and caught.value.retryable is retryable


def test_the_local_mrz_reader_reads_the_ocr_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    # Ejemplo TD3 de ICAO Doc 9303.
    mrz = [
        "PASAPORTE",
        "P<UTOERIKSSON<<ANNA<MARIA<<<<<<<<<<<<<<<<<<<",
        "L898902C36UTO7408122F1204159ZE184226B<<<<<10",
    ]
    fake = _FakeDocumentAi(_document([(line, []) for line in mrz]))
    record = LocalMrzReader(_ocr(monkeypatch, fake)).read(TENANT, FRONT)
    assert record.document_number == "L898902C3"


def test_the_ocr_text_never_reaches_a_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, capsys: Any
) -> None:
    secret = "CANARIO-OCR-7731"
    records: list[str] = []
    monkeypatch.setattr(
        logging.Logger,
        "_log",
        lambda self, level, msg, args, **kwargs: records.append(f"{msg} {args} {kwargs}"),
    )
    monkeypatch.setattr(logging.Logger, "isEnabledFor", lambda self, level: True)
    ocr = _ocr(monkeypatch, _FakeDocumentAi(_document([(secret, [])])))
    text = ocr.detect_text(TENANT, FRONT).text
    assert text == secret
    _extract(_llm(monkeypatch, _FakeAnthropic(_tool(CLAIMS))), FRONT, text=text)
    with pytest.raises(ProviderContractViolationError):
        _extract(_llm(monkeypatch, _FakeAnthropic([])), FRONT, text=text)
    out = capsys.readouterr()
    assert secret not in f"{records}{caplog.text}{out.out}{out.err}"


# ---------------------------------------------------------------------- Reducción de la imagen


class _FakeCv2:
    """El tamaño de la salida es proporcional a los píxeles; no decodifica lo corrupto."""

    IMREAD_COLOR = 1
    INTER_AREA = 3
    IMWRITE_JPEG_QUALITY = 1
    error = RuntimeError

    def __init__(self, bytes_per_pixel: float) -> None:
        self.bytes_per_pixel = bytes_per_pixel
        self.sizes: list[tuple[int, int]] = []

    def imdecode(self, buffer: bytes, flags: int) -> Any:
        assert flags == self.IMREAD_COLOR  # con otra, no se aplica la orientación EXIF
        return None if b"corrupta" in buffer else SimpleNamespace(shape=(6000, 8000, 3))

    def resize(self, image: Any, size: tuple[int, int], interpolation: int) -> tuple[int, int]:
        self.sizes.append(size)
        return size

    def imencode(self, extension: str, size: tuple[int, int], params: list[int]) -> Any:
        length = int(size[0] * size[1] * self.bytes_per_pixel)
        return True, SimpleNamespace(tobytes=lambda: JPEG[:3] + bytes(length - 3))


def _use_vision(monkeypatch: pytest.MonkeyPatch, cv2: Any) -> None:
    numpy = SimpleNamespace(uint8=None, frombuffer=lambda data, dtype: data)
    modules = {"cv2": cv2, "numpy": numpy}
    monkeypatch.setattr(document_model.importlib, "import_module", lambda name: modules[name])


@pytest.mark.parametrize("size", [6_000_000, 12_000_000])
@pytest.mark.parametrize("build", [jpeg_bytes, png_bytes])
def test_a_large_image_is_reduced_before_sending(
    monkeypatch: pytest.MonkeyPatch, size: int, build: Any
) -> None:
    cv2 = _FakeCv2(bytes_per_pixel=0.7)
    _use_vision(monkeypatch, cv2)
    data = build(8000, 6000, size)
    fake = _FakeAnthropic(_tool(CLAIMS))
    _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    source = fake.calls[0]["messages"][0]["content"][1]["source"]
    assert source["media_type"] == "image/jpeg"
    assert 0 < len(base64.b64decode(source["data"])) <= ai.MAX_IMAGE_BYTES
    # Conserva la proporción y baja de escalón hasta caber.
    assert cv2.sizes == [(4096, 3072), (3072, 2304)]


@pytest.mark.parametrize(("width", "height", "reduced"), [(9000, 10, True), (8000, 6000, False)])
def test_a_light_image_is_reduced_only_beyond_the_maximum_side(
    monkeypatch: pytest.MonkeyPatch, width: int, height: int, reduced: bool
) -> None:
    _use_vision(monkeypatch, _FakeCv2(bytes_per_pixel=0.1))
    data = jpeg_bytes(width, height)
    fake = _FakeAnthropic(_tool(CLAIMS))
    _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    source = fake.calls[0]["messages"][0]["content"][1]["source"]
    assert (base64.b64decode(source["data"]) != data) is reduced


@pytest.mark.parametrize(
    ("data", "bytes_per_pixel"),
    [
        (jpeg_bytes(8000, 6000) + b"corrupta" + bytes(6_000_000), 0.7),
        (jpeg_bytes(8000, 6000, 6_000_000), 100.0),
    ],
    ids=["corrupt", "still-too-large"],
)
def test_an_image_that_cannot_be_reduced_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, data: bytes, bytes_per_pixel: float
) -> None:
    _use_vision(monkeypatch, _FakeCv2(bytes_per_pixel))
    fake = _FakeAnthropic(_tool(CLAIMS))
    with pytest.raises(ValidationError):
        _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    assert fake.calls == []


def test_without_opencv_a_large_image_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(name: str) -> Any:
        raise ImportError(name)

    monkeypatch.setattr(document_model.importlib, "import_module", _missing)
    data = jpeg_bytes(8000, 6000, 6_000_000)
    fake = _FakeAnthropic(_tool(CLAIMS))
    with pytest.raises(MissingDependencyError):
        _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    assert fake.calls == []


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(1200, 800, frame_marker=0xC3),
        jpeg_bytes(1200, 800).partition(b"\xff\xda")[0],
    ],
    ids=["sof3", "cut-before-the-first-scan"],
)
def test_a_jpeg_without_a_readable_header_never_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    fake = _FakeAnthropic(_tool(CLAIMS))
    with pytest.raises(ValidationError):
        _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    assert fake.calls == []


@pytest.mark.parametrize("progressive", [False, True])
def test_a_common_jpeg_is_sent_untouched(
    monkeypatch: pytest.MonkeyPatch, progressive: bool
) -> None:
    data = jpeg_bytes(1200, 800, progressive=progressive)
    fake = _FakeAnthropic(_tool(CLAIMS))
    _extract(_llm(monkeypatch, fake, data), _ref(FRONT.key, data))
    source = fake.calls[0]["messages"][0]["content"][1]["source"]
    assert base64.b64decode(source["data"]) == data
