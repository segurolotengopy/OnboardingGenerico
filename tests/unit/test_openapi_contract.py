"""El contrato OpenAPI debe describir los campos que la API responde hoy (snake_case).

Solo cubre las rutas de liveness y selfie: el resto del contrato todavía no coincide
con los manejadores y así lo declara `info.description`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from onboarding_generico.application.start_liveness import StartLivenessResult
from onboarding_generico.application.submit_selfie import SubmitSelfieResult

_SPEC = Path(__file__).resolve().parents[2] / "api" / "openapi.yaml"


@pytest.fixture(scope="module")
def spec() -> dict[str, Any]:
    loaded = yaml.safe_load(_SPEC.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _schema(spec: dict[str, Any], name: str) -> dict[str, Any]:
    schema: dict[str, Any] = spec["components"]["schemas"][name]
    return schema


def _shape(payload: dict[str, Any]) -> dict[str, Any]:
    """Árbol de claves de una respuesta, con los objetos anidados fijos."""
    return {
        key: _shape(value)
        if isinstance(value, dict) and key in {"liveness", "face_match"}
        else None
        for key, value in payload.items()
    }


def _schema_shape(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema["properties"]
    return {
        key: _schema_shape(value) if key in {"liveness", "face_match"} else None
        for key, value in properties.items()
    }


def test_liveness_ticket_matches_the_response(spec: dict[str, Any]) -> None:
    result = StartLivenessResult(
        session_id="s", provider_session_id="p", client_token="t", expires_in_seconds=180
    )
    schema = _schema(spec, "LivenessSessionTicket")
    assert set(schema["properties"]) == set(result.as_dict())
    assert set(schema["required"]) == set(result.as_dict())


def test_selfie_result_matches_the_response(spec: dict[str, Any]) -> None:
    """Incluye `liveness.retry_allowed`, que agrega el cambio de la prueba de vida."""
    result = SubmitSelfieResult(
        session_id="s",
        state="PROCESSING",
        liveness_score=0.97,
        liveness_passed=True,
        injection_detected=False,
        similarity=0.93,
        matched=True,
        grey_band=False,
        steps={},
        evidence_ids=(),
    )
    schema = _schema(spec, "SubmitSelfieResult")
    assert _schema_shape(schema) == _shape(result.as_dict())
    assert set(schema["required"]) == set(result.as_dict())


def test_selfie_request_uses_the_fields_the_handlers_read(spec: dict[str, Any]) -> None:
    schema = _schema(spec, "SubmitSelfieRequest")
    assert set(schema["properties"]) == {
        "session_id",
        "object_key",
        "sha256",
        "size_bytes",
        "liveness_session_id",
    }


def test_selfie_path_is_documented(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/sessions/{sessionId}/selfie"]["post"]
    assert {"200", "400", "403", "404", "409", "502"} <= set(operation["responses"])
