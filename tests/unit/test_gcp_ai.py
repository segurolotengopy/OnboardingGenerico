"""`DocumentAiOcr` y `ClaudeOnVertexLlm` con dobles de los clientes (sin red)."""

from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace
from typing import Any

import pytest

from onboarding_generico.adapters.gcp import ai
from onboarding_generico.adapters.gcp.ai import ClaudeOnVertexLlm
from onboarding_generico.application.submit_document import IDENTITY_SCHEMA
from onboarding_generico.config import Settings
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

TENANT = TenantId("acme")
SETTINGS = Settings(
    gcp_project="proyecto-de-prueba",
    region="us-central1",
    documentai_processor_id="proc-1",
    documentai_location="us",
)
JPEG = b"\xff\xd8\xff" + b"imagen sintetica"
PNG = b"\x89PNG\r\n\x1a\n" + b"imagen sintetica"

# Datos inventados para la prueba: no corresponden a ninguna persona.
OCR_TEXT = "NOMBRES: MARIA JOSE\nAPELLIDOS PEREZ LOPEZ\nN° 1.234.567-8\nSEXO F"
CLAIMS = {"first_name": "Maria Jose", "id_number": "1.234.567-8", "sex": "F"}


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
            content=self.content, usage=SimpleNamespace(input_tokens=10, output_tokens=2)
        )


def _tool(data: Any) -> list[Any]:
    return [SimpleNamespace(type="tool_use", input=data)]


def _llm(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeAnthropic, data: bytes = JPEG
) -> ClaudeOnVertexLlm:
    monkeypatch.setattr(ai, "require", lambda module, package: fake)
    return ClaudeOnVertexLlm(SETTINGS, model_id="modelo-de-prueba", storage=_Storage(data))  # type: ignore[arg-type]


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
    assert fake.clients == [{"region": "us-central1", "project_id": "proyecto-de-prueba"}]
    assert fake.calls[0]["model"] == result.model_id == "modelo-de-prueba"
    assert result.usage.input_tokens == 10


@pytest.mark.parametrize("data", [b"%PDF-", b"GIF89a", JPEG + bytes(8_000_000)])
def test_an_unsupported_or_oversized_image_is_not_sent(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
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
    ],
)
def test_a_malformed_answer_breaks_the_contract(
    monkeypatch: pytest.MonkeyPatch, content: Any
) -> None:
    with pytest.raises(ProviderContractViolationError):
        _extract(_llm(monkeypatch, _FakeAnthropic(content)), FRONT)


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


def test_without_model_nothing_is_called() -> None:
    llm = ClaudeOnVertexLlm(SETTINGS, storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError):
        _extract(llm, FRONT)


def test_a_missing_sdk_names_the_gcp_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(module: str, package: str) -> Any:
        raise MissingDependencyError(package, "gcp")

    monkeypatch.setattr(ai, "require", _missing)
    llm = ClaudeOnVertexLlm(SETTINGS, model_id="m", storage=_Storage())  # type: ignore[arg-type]
    with pytest.raises(MissingDependencyError) as caught:
        _extract(llm, FRONT)
    assert caught.value.details["extra"] == "gcp"
