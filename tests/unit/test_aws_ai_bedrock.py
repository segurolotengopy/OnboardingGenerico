"""`BedrockLlm`: imagen en base64 y confianza por campo cruzada con el texto del OCR."""

from __future__ import annotations

import base64
import io
import json
from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import BedrockLlm
from onboarding_generico.application.submit_document import IDENTITY_SCHEMA
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import ProviderUnavailableError, ValidationError
from onboarding_generico.ports.llm import ExtractionResult

TENANT = TenantId("acme")
KEY = "tenants/acme/sessions/s/DOC_FRONT"
REF = ObjectRef(uri=f"s3://b/{KEY}", bucket="b", key=KEY, sha256="0" * 64)
JPEG = b"\xff\xd8\xff" + b"imagen sintetica"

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


class _FakeBedrock:
    def __init__(self, claims: dict[str, Any]) -> None:
        self.claims = claims
        self.calls: list[dict[str, Any]] = []

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        payload = {"content": [{"type": "tool_use", "input": self.claims}]}
        return {"body": io.BytesIO(json.dumps(payload).encode())}


def _extract(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any], text: str = OCR_TEXT
) -> tuple[ExtractionResult, _FakeBedrock]:
    fake = _FakeBedrock(claims)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(Settings(), storage=_Storage())  # type: ignore[arg-type]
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
    fake = _FakeBedrock({"first_name": "Mariana"})
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    result = BedrockLlm(Settings()).extract_structured(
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
    result, _ = _extract(monkeypatch, {field: value}, text=text)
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
    result, _ = _extract(monkeypatch, {"sex": "F"}, text=text)
    assert result.field_confidence["sex"] == 1.0


def test_a_missing_required_field_gets_no_confidence(monkeypatch: pytest.MonkeyPatch) -> None:
    result, _ = _extract(monkeypatch, {"first_name": "Maria Jose"})
    assert result.field_confidence["id_number"] == 0.0


@pytest.mark.parametrize("claims", [{}, {"document_type": "BO_CI"}, CLAIMS])
def test_without_ocr_text_nothing_is_confirmed(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any]
) -> None:
    result, _ = _extract(monkeypatch, claims, text="")
    assert result.min_field_confidence == 0.0 and float(result.confidence) == 0.0


def test_an_unsupported_image_is_not_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeBedrock(CLAIMS)
    monkeypatch.setattr(ai, "client", lambda service, region: fake)
    llm = BedrockLlm(Settings(), storage=_Storage(b"%PDF-"))  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        llm.extract_structured(TENANT, "p", IDENTITY_SCHEMA, image_refs=(REF,))
    assert fake.calls == []


def test_a_service_error_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(service: str, region: str) -> Any:
        raise RuntimeError("sin red")

    monkeypatch.setattr(ai, "client", _fail)
    with pytest.raises(ProviderUnavailableError):
        BedrockLlm(Settings()).extract_structured(TENANT, "p", IDENTITY_SCHEMA)
