"""`BedrockLlm`: imagen en base64 y confianza por campo cruzada con el texto del OCR."""

from __future__ import annotations

import base64
import io
import json
from types import SimpleNamespace
from typing import Any

import pytest
from image_headers import jpeg_bytes, png_bytes

from onboarding_generico.adapters import document_model
from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import BedrockLlm
from onboarding_generico.application.submit_document import IDENTITY_SCHEMA
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import (
    ConfigurationError,
    MissingDependencyError,
    ProviderContractViolationError,
    ProviderUnavailableError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.ports.llm import ExtractionResult

TENANT = TenantId("acme")
SETTINGS = Settings(bedrock_model_id="modelo-de-prueba")
KEY = "tenants/acme/sessions/s/DOC_FRONT"
REF = ObjectRef(uri=f"s3://b/{KEY}", bucket="b", key=KEY, sha256="0" * 64)
JPEG = jpeg_bytes(1200, 800)

# Datos inventados para la prueba: no corresponden a ninguna persona.
OCR_TEXT = """NOMBRES: MARÍA   JOSÉ
APELLIDOS
PEREZ
LOPEZ
N° 1.234.567-8
NACIMIENTO 05/03/1990
VENCE 2030.12.31
SEXO F"""

CLAIMS = {
    "first_name": "Maria Jose",
    "last_name": "PÉREZ LÓPEZ",
    "id_number": "1.234.567-8",
    "birth_date": "1990-03-05",
    "expiry_date": "2030-12-31",
    "sex": "F",
    "document_type": "BO_CI",
}


class _Storage:
    def __init__(self, data: bytes = JPEG) -> None:
        self.data = data

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        assert (tenant_id, ref) == (TENANT, REF)
        return self.data


def _tool(data: Any, name: str = "emit_identity_claims") -> dict[str, Any]:
    return {"type": "tool_use", "name": name, "input": data}


class _FakeBedrock:
    def __init__(
        self, claims: dict[str, Any], content: Any = None, stop_reason: Any = "tool_use"
    ) -> None:
        self.claims = claims
        self.content = [_tool(claims)] if content is None else content
        self.stop_reason = stop_reason
        self.raw: bytes | None = None
        self.calls: list[dict[str, Any]] = []

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        payload = {"content": self.content, "stop_reason": self.stop_reason}
        raw = json.dumps(payload).encode() if self.raw is None else self.raw
        return {"body": io.BytesIO(raw)}


def _complete(claims: dict[str, Any]) -> dict[str, Any]:
    """Los obligatorios que la prueba no da van vacíos, como pide la instrucción."""
    return {**dict.fromkeys(IDENTITY_SCHEMA["required"], ""), **claims}


def _extract(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any], text: str = OCR_TEXT
) -> tuple[ExtractionResult, _FakeBedrock]:
    fake = _FakeBedrock(claims)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(SETTINGS, storage=_Storage())  # type: ignore[arg-type]
    result = llm.extract_structured(
        TENANT, f"Extraiga los campos.\n{text}", IDENTITY_SCHEMA, image_refs=(REF,)
    )
    return result, fake


def test_the_image_is_sent_in_base64_without_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake = _extract(monkeypatch, CLAIMS)
    assert len(fake.calls) == 1
    body = fake.calls[0]["body"]
    assert "s3://" not in body and "s3Location" not in body
    assert json.loads(body)["messages"][0]["content"][1] == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": base64.b64encode(JPEG).decode(),
        },
    }


def test_values_that_differ_only_in_format_are_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _extract(monkeypatch, CLAIMS)
    assert result.field_confidence == dict.fromkeys(set(CLAIMS) - {"document_type"}, 1.0)
    assert result.min_field_confidence == 1.0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("first_name", "Mariana"),
        ("id_number", "1.234.567"),  # prefijo de otro número: no cuenta
        ("birth_date", "1990-05-03"),  # día y mes invertidos
        ("expiry_date", "2031-12-31"),
        ("sex", "M"),
        ("nationality", "BOL"),
    ],
)
def test_a_value_absent_from_the_ocr_gets_no_confidence(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str
) -> None:
    result, _ = _extract(monkeypatch, {**CLAIMS, field: value})
    assert result.field_confidence[field] == 0.0
    assert result.worst_field == field
    assert result.min_field_confidence == 0.0


@pytest.mark.parametrize(
    "line", ["NACIMIENTO:5/3/1990", "NACIMIENTO 05 03 1990", "NACIMIENTO 1990-03-05"]
)
def test_date_separators_do_not_matter(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    result, _ = _extract(monkeypatch, CLAIMS, text=OCR_TEXT.replace("NACIMIENTO 05/03/1990", line))
    assert result.field_confidence["birth_date"] == 1.0


def test_the_instruction_line_is_not_ocr_text(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBedrock(_complete({"first_name": "Mariana"}))
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    result = BedrockLlm(SETTINGS).extract_structured(
        TENANT, f"Extraiga los campos de Mariana.\n{OCR_TEXT}", IDENTITY_SCHEMA
    )
    assert result.field_confidence["first_name"] == 0.0


@pytest.mark.parametrize(
    ("field", "value", "text"),
    [
        ("id_number", "12345678", "SERIE 1234\n5678"),
        ("id_number", "12345678", "SERIE 1234 5678"),
        ("id_number", "5678", "SERIE 1234-5678"),
        ("birth_date", "1990-03-05", "05/03\n1990"),
        ("sex", "M", "NOMBRE JUAN M PEREZ"),
        ("sex", "M", "SEXO F\nM"),
        ("sex", "M", "SEXO M/F: F"),
        ("sex", "F", "SEXO M/F: F"),
        ("sex", "M", "SEXO M [] FEMENINO [X]"),
        ("sex", "M", "SEXO M o F: F"),
        ("sex", "M", "SEXO M\nSEXO F"),
        ("id_number", "05/03/1990", "NACIMIENTO 05/03/1990"),
        ("id_number", "1990-03-05", "NACIMIENTO 1990-03-05"),
        ("sex", "M", "SEXO M F"),
        ("sex", "M", "SEXO: M [ ] F [X]"),
        ("sex", "M", "SEXO\nM\nF"),
        ("sex", "M", "SEXO\nM JUAN"),
        ("id_number", "12345678", "1234/5678"),
        ("id_number", "12345678", "1234-5678"),
        ("id_number", "12345678", "1234.5678"),
        ("id_number", "05031990", "NACIMIENTO 05/03/1990"),
        ("id_number", "12345678", "N° 1.234.567-8"),
    ],
)
def test_loose_fragments_do_not_confirm(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str, text: str
) -> None:
    result, _ = _extract(monkeypatch, _complete({field: value}), text=text)
    assert result.field_confidence[field] == 0.0


@pytest.mark.parametrize(
    "text",
    [
        "SEXO: F",
        "Sexo/Sex F",
        "SEXO\nF",
        "F 1\nGÉNERO F",
        "SEXO F NACIONALIDAD BOL",
    ],
)
def test_sex_is_confirmed_next_to_its_label(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    result, _ = _extract(monkeypatch, _complete({"sex": "F"}), text=text)
    assert result.field_confidence["sex"] == 1.0


def test_a_missing_required_field_gets_no_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _extract(monkeypatch, _complete({"first_name": "Maria Jose"}))
    assert result.field_confidence["id_number"] == 0.0


@pytest.mark.parametrize("claims", [_complete({}), _complete({"document_type": "BO_CI"}), CLAIMS])
def test_without_ocr_text_nothing_is_confirmed(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    result, _ = _extract(monkeypatch, claims, text="")
    assert result.min_field_confidence == 0.0 and float(result.confidence) == 0.0


def test_an_unsupported_image_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBedrock(CLAIMS)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(SETTINGS, storage=_Storage(b"%PDF-"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        llm.extract_structured(TENANT, "p", IDENTITY_SCHEMA, image_refs=(REF,))
    assert fake.calls == []


def test_a_service_error_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(service: str, region: str) -> Any:
        raise RuntimeError("sin red")

    monkeypatch.setattr(ai, "client", _fail)
    with pytest.raises(ProviderUnavailableError):
        BedrockLlm(SETTINGS).extract_structured(TENANT, "p", IDENTITY_SCHEMA)


def _run(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeBedrock, data: bytes = JPEG
) -> ExtractionResult:
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(SETTINGS, storage=_Storage(data))  # type: ignore[arg-type]
    return llm.extract_structured(
        TENANT, f"Extraiga los campos.\n{OCR_TEXT}", IDENTITY_SCHEMA, image_refs=(REF,)
    )


def test_the_tool_is_requested_but_not_forced(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake = _extract(monkeypatch, CLAIMS)
    body = json.loads(fake.calls[0]["body"])
    assert body["tool_choice"] == {"type": "auto"}
    content = body["messages"][0]["content"]
    assert "emit_identity_claims" in content[-1]["text"]
    assert content[0]["text"] == f"Extraiga los campos.\n{OCR_TEXT}"


@pytest.mark.parametrize(
    "content",
    [
        [],
        "texto",
        [{"type": "text", "text": '{"first_name": "Maria"}'}],
        [_tool(None)],
        [_tool([1])],
        [_tool(CLAIMS, name="otra")],
        [_tool(CLAIMS), _tool(CLAIMS)],
        [_tool({k: v for k, v in CLAIMS.items() if k != "birth_date"})],
        [_tool({**CLAIMS, "place_of_birth": "x"})],
        [_tool({**CLAIMS, "id_number": 1234567})],
        [_tool({**CLAIMS, "sex": "Z"})],
    ],
)
def test_a_malformed_answer_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, content: Any
) -> None:
    with pytest.raises(ProviderContractViolationError):
        _run(monkeypatch, _FakeBedrock(CLAIMS, content=content))


@pytest.mark.parametrize("stop_reason", ["max_tokens", "end_turn", "refusal", None])
def test_only_a_tool_use_stop_reason_is_accepted(
    monkeypatch: pytest.MonkeyPatch, stop_reason: str | None
) -> None:
    with pytest.raises(ProviderContractViolationError):
        _run(monkeypatch, _FakeBedrock(CLAIMS, stop_reason=stop_reason))


@pytest.mark.parametrize("raw", [b"{cortada", b"[]", b"\xff"])
def test_an_unreadable_answer_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, raw: bytes
) -> None:
    fake = _FakeBedrock(CLAIMS)
    fake.raw = raw
    with pytest.raises(ProviderContractViolationError) as caught:
        _run(monkeypatch, fake)
    assert caught.value.__cause__ is None


def test_images_of_two_sessions_are_not_mixed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBedrock(CLAIMS)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(SETTINGS, storage=_Storage())  # type: ignore[arg-type]
    for key, error in (
        ("tenants/acme/sessions/t/DOC_BACK", ValidationError),
        ("tenants/otro/sessions/s/DOC_BACK", TenantIsolationError),
    ):
        other = ObjectRef(uri=f"s3://b/{key}", bucket="b", key=key, sha256="0" * 64)
        with pytest.raises(error):
            llm.extract_structured(TENANT, "p", IDENTITY_SCHEMA, image_refs=(REF, other))
    assert fake.calls == []


class _FakeCv2:
    """El tamaño de la salida es proporcional a los píxeles."""

    IMREAD_COLOR = 1
    INTER_AREA = 3
    IMREAD_REDUCED_COLOR_2 = 17
    IMREAD_REDUCED_COLOR_4 = 33
    IMWRITE_JPEG_QUALITY = 1
    error = RuntimeError

    def __init__(self) -> None:
        self.sizes: list[tuple[int, int]] = []
        self.flags: list[int] = []

    def imdecode(self, buffer: bytes, flags: int) -> Any:
        self.flags.append(flags)
        return SimpleNamespace(shape=(6000, 9000, 3))

    def resize(self, image: Any, size: tuple[int, int], interpolation: int) -> tuple[int, int]:
        self.sizes.append(size)
        return size

    def imencode(self, extension: str, size: tuple[int, int], params: list[int]) -> Any:
        length = int(size[0] * size[1] * 0.5)
        return True, SimpleNamespace(tobytes=lambda: JPEG[:3] + bytes(length - 3))


def _use_vision(monkeypatch: pytest.MonkeyPatch) -> _FakeCv2:
    cv2 = _FakeCv2()
    numpy = SimpleNamespace(uint8=None, frombuffer=lambda data, dtype: data)
    modules = {"cv2": cv2, "numpy": numpy}
    monkeypatch.setattr(document_model.importlib, "import_module", lambda name: modules[name])
    return cv2


def _sent_image(fake: _FakeBedrock) -> tuple[str, bytes]:
    source = json.loads(fake.calls[0]["body"])["messages"][0]["content"][1]["source"]
    return source["media_type"], base64.b64decode(source["data"])


def test_an_image_at_the_limit_is_sent_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unused(name: str) -> Any:
        raise AssertionError("no debe cargar OpenCV")

    monkeypatch.setattr(document_model.importlib, "import_module", _unused)
    data = jpeg_bytes(4000, 3000, 3_750_000)
    fake = _FakeBedrock(CLAIMS)
    _run(monkeypatch, fake, data)
    assert _sent_image(fake) == ("image/jpeg", data)


@pytest.mark.parametrize("build", [jpeg_bytes, png_bytes])
def test_an_image_over_the_limit_is_reduced(monkeypatch: pytest.MonkeyPatch, build: Any) -> None:
    cv2 = _use_vision(monkeypatch)
    fake = _FakeBedrock(CLAIMS)
    _run(monkeypatch, fake, build(9000, 6000, 3_750_001))
    media_type, sent = _sent_image(fake)
    assert media_type == "image/jpeg" and 0 < len(sent) <= 3_750_000
    # Lados dentro de la primera medida que cabe, con la misma proporción.
    assert cv2.sizes == [(4096, 2731), (3072, 2048)]


def test_without_opencv_a_large_image_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(name: str) -> Any:
        raise ImportError(name)

    monkeypatch.setattr(document_model.importlib, "import_module", _missing)
    fake = _FakeBedrock(CLAIMS)
    with pytest.raises(MissingDependencyError):
        _run(monkeypatch, fake, jpeg_bytes(4000, 3000, 3_750_001))
    assert fake.calls == []


def test_the_model_comes_from_the_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    result, fake = _extract(monkeypatch, CLAIMS)
    assert fake.calls[0]["modelId"] == result.model_id == "modelo-de-prueba"
    assert load_settings({"OG_BEDROCK_MODEL_ID": " m "}).bedrock_model_id == "m"
    assert load_settings({}).bedrock_model_id == ""


def test_without_model_the_first_extraction_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBedrock(CLAIMS)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(Settings(), storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError) as caught:
        llm.extract_structured(TENANT, "p", IDENTITY_SCHEMA, image_refs=(REF,))
    assert caught.value.details["variable"] == "OG_BEDROCK_MODEL_ID"
    assert fake.calls == []


@pytest.mark.parametrize("build", [jpeg_bytes, png_bytes])
@pytest.mark.parametrize(("width", "height"), [(8000, 100), (100, 8000)])
def test_a_side_at_the_limit_is_sent_as_it_is(
    monkeypatch: pytest.MonkeyPatch, build: Any, width: int, height: int
) -> None:
    cv2 = _use_vision(monkeypatch)
    data = build(width, height)
    fake = _FakeBedrock(CLAIMS)
    _run(monkeypatch, fake, data)
    assert _sent_image(fake)[1] == data and cv2.sizes == []


@pytest.mark.parametrize("build", [jpeg_bytes, png_bytes])
@pytest.mark.parametrize(("width", "height"), [(8001, 100), (100, 8001)])
def test_one_pixel_over_the_side_is_reduced_even_if_the_bytes_fit(
    monkeypatch: pytest.MonkeyPatch, build: Any, width: int, height: int
) -> None:
    cv2 = _use_vision(monkeypatch)
    data = build(width, height)
    fake = _FakeBedrock(CLAIMS)
    _run(monkeypatch, fake, data)
    media_type, sent = _sent_image(fake)
    assert media_type == "image/jpeg" and sent != data
    assert cv2.sizes and max(cv2.sizes[-1]) <= 8000


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(65535, 65535),
        png_bytes(2**31, 2**31),
        png_bytes(100_000, 2000),
        jpeg_bytes(0, 100),
        # Grande en bytes y sin dimensiones legibles: tampoco se decodifica.
        JPEG[:3] + bytes(3_750_001),
    ],
    ids=["jpeg", "png", "long", "zero", "unreadable"],
)
def test_absurd_dimensions_are_rejected_without_decoding(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    def _unused(name: str) -> Any:
        raise AssertionError("no debe cargar OpenCV")

    monkeypatch.setattr(document_model.importlib, "import_module", _unused)
    fake = _FakeBedrock(CLAIMS)
    with pytest.raises(ValidationError):
        _run(monkeypatch, fake, data)
    assert fake.calls == []


@pytest.mark.parametrize(
    ("data", "factor"),
    [
        (jpeg_bytes(10500, 8000, 3_750_001), 1),  # 84 MP: entra a tamaño completo
        (jpeg_bytes(12000, 10000, 3_750_001), 2),
        (jpeg_bytes(12000, 10000, 3_750_001, progressive=True), 2),
        (jpeg_bytes(12000, 10000, 3_750_001, scanned=1), 2),  # secuencial de varias pasadas
        (png_bytes(12000, 10000, 3_750_001), 2),
        (jpeg_bytes(9000, 7000, 3_750_001, progressive=True, sampling=(0x11,) * 3), 2),
        (jpeg_bytes(8160, 6120, 3_750_001), 1),
    ],
    ids=["84mp", "120mp", "progressive", "multiscan", "png", "progressive-444", "phone"],
)
def test_a_large_image_is_decoded_already_reduced(
    monkeypatch: pytest.MonkeyPatch, data: bytes, factor: int
) -> None:
    cv2 = _use_vision(monkeypatch)
    _run(monkeypatch, _FakeBedrock(CLAIMS), data)
    flags = {1: cv2.IMREAD_COLOR, 2: cv2.IMREAD_REDUCED_COLOR_2, 4: cv2.IMREAD_REDUCED_COLOR_4}
    assert cv2.flags == [flags[factor]]


@pytest.mark.parametrize(
    "data",
    [
        jpeg_bytes(12000, 10000, progressive=True, sampling=(0x11,) * 3),
        jpeg_bytes(12000, 10000, 3_750_001, progressive=True, sampling=(0x11,) * 4),
        png_bytes(9000, 100, animated=True),
    ],
    ids=["progressive-444", "progressive-cmyk", "animated"],
)
def test_an_image_that_needs_too_much_memory_is_rejected(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    cv2 = _use_vision(monkeypatch)
    fake = _FakeBedrock(CLAIMS)
    with pytest.raises(ValidationError):
        _run(monkeypatch, fake, data)
    assert cv2.flags == [] and fake.calls == []


def test_the_header_is_read_like_libjpeg_does() -> None:
    data = jpeg_bytes(9000, 10)
    # Bytes ajenos y relleno entre segmentos, que libjpeg salta.
    noisy = data[:8] + b"basura\xff\x00\xff\xff" + data[8:]
    header = document_model.read_header(noisy)
    assert header is not None and (header.width, header.height) == (9000, 10)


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
    fake = _FakeBedrock(CLAIMS)
    with pytest.raises(ValidationError):
        _run(monkeypatch, fake, data)
    assert fake.calls == []


@pytest.mark.parametrize("progressive", [False, True])
def test_a_common_jpeg_is_sent_untouched(
    monkeypatch: pytest.MonkeyPatch, progressive: bool
) -> None:
    data = jpeg_bytes(1200, 800, progressive=progressive)
    fake = _FakeBedrock(CLAIMS)
    _run(monkeypatch, fake, data)
    assert _sent_image(fake) == ("image/jpeg", data)
