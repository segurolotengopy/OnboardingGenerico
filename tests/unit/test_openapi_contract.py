"""El contrato OpenAPI debe describir las rutas y los campos que la API tiene hoy (snake_case).

Cubre todas las rutas del contrato: sesiones, artefactos, liveness, selfie, decisión,
revisión y salud. Las rutas sin manejador no figuran en él.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml

from onboarding_generico.application.handle_manual_review import (
    ResolveCaseResult,
    ReviewCaseView,
)
from onboarding_generico.application.record_relationship_end import RecordRelationshipEndResult
from onboarding_generico.application.resolve_decision import ResolveDecisionResult
from onboarding_generico.application.start_liveness import StartLivenessResult
from onboarding_generico.application.start_session import StartSessionResult, UploadTarget
from onboarding_generico.application.submit_document import SubmitDocumentResult
from onboarding_generico.application.submit_selfie import SubmitSelfieResult
from onboarding_generico.domain.enums import Capability, EvidenceKind, ReviewField
from onboarding_generico.ports.human_review import ReviewReason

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
        "object_key",
        "sha256",
        "size_bytes",
        "liveness_session_id",
    }


def test_selfie_path_is_documented(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/sessions/{sessionId}/selfie"]["post"]
    assert {"200", "400", "403", "404", "409", "502"} <= set(operation["responses"])


def _walk_refs(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from _walk_refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_refs(item)


def _resolve(spec: dict[str, Any], ref: str) -> Any:
    assert ref.startswith("#/"), ref
    node: Any = spec
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def test_every_reference_resolves(spec: dict[str, Any]) -> None:
    refs = set(_walk_refs(spec))
    assert refs
    for ref in refs:
        _resolve(spec, ref)


def test_paths_match_the_handlers(spec: dict[str, Any]) -> None:
    """Cada ruta del contrato tiene manejador y no hay rutas sin manejador."""
    operations = {
        (path, method.upper())
        for path, item in spec["paths"].items()
        for method in item
        if method in {"get", "post", "put", "delete", "patch"}
    }
    assert operations == {
        ("/sessions", "POST"),
        ("/sessions/{sessionId}/artifacts", "POST"),
        ("/sessions/{sessionId}/uploads", "POST"),
        ("/sessions/{sessionId}/liveness", "POST"),
        ("/sessions/{sessionId}/selfie", "POST"),
        ("/sessions/{sessionId}/decision", "POST"),
        ("/reviews:next", "POST"),
        ("/reviews:resolve", "POST"),
        ("/subjects:relationship-ended", "POST"),
        ("/healthz", "GET"),
    }


def test_description_does_not_list_stale_differences(spec: dict[str, Any]) -> None:
    assert "todavía no coinciden" not in spec["info"]["description"]


def test_create_session_matches_the_response_and_request(spec: dict[str, Any]) -> None:
    result = StartSessionResult(
        session_id="s",
        state="CREATED",
        spec_key="k",
        spec_version="1",
        spec_hash="h",
        upload_targets=(
            UploadTarget(
                slot="DOC_FRONT",
                url="u",
                max_bytes=1,
                mime_types=("image/jpeg",),
                expires_in_seconds=60,
                required_headers={"Content-Type": "image/jpeg"},
            ),
        ),
    )
    schema = _schema(spec, "CreateSessionResult")
    payload = result.as_dict()
    assert set(schema["properties"]) == set(payload)
    assert set(schema["required"]) == set(payload)
    assert set(schema["properties"]["spec"]["properties"]) == set(payload["spec"])
    target = schema["properties"]["upload_targets"]["items"]
    assert set(target["properties"]) == set(payload["upload_targets"][0])
    request = _schema(spec, "CreateSessionRequest")
    assert set(request["properties"]) == {
        "subject_ref",
        "country",
        "document_type",
        "tier",
        "external_ref",
    }
    assert set(request["required"]) == {"subject_ref", "country", "document_type"}


def test_document_request_and_result(spec: dict[str, Any]) -> None:
    request = _schema(spec, "SubmitDocumentRequest")
    assert set(request["properties"]) == {
        "slot",
        "object_key",
        "sha256",
        "content_type",
        "size_bytes",
    }
    assert request["properties"]["slot"]["enum"] == ["DOC_FRONT", "DOC_BACK"]
    result = SubmitDocumentResult(
        session_id="s",
        state="COLLECTING",
        slot="DOC_FRONT",
        steps={},
        mrz_valid=None,
        mrz_failed_checks=(),
        discrepancies=(),
        minor_discrepancies=(),
        evidence_ids=(),
        recapture_required=False,
    )
    schema = _schema(spec, "SubmitDocumentResult")
    payload = result.as_dict()
    assert set(schema["properties"]) - {"upload_target"} == set(payload)
    assert set(schema["required"]) == set(payload)
    target = UploadTarget(
        slot="DOC_FRONT",
        url="u",
        max_bytes=1,
        mime_types=("image/jpeg",),
        expires_in_seconds=60,
        required_headers={},
    )
    issued = replace(result, upload_target=target, upload_object_key="k").as_dict()
    assert set(schema["properties"]) == set(issued)
    assert set(_schema(spec, "IssuedUploadTarget")["required"]) == set(issued["upload_target"])
    for nested in ("mrz", "cross_check"):
        assert set(schema["properties"][nested]["properties"]) == set(payload[nested])


def test_decision_result_matches_the_response(spec: dict[str, Any]) -> None:
    result = ResolveDecisionResult(
        session_id="s",
        state="DECIDED",
        outcome="SIGNALS_ONLY",
        issuer="SIGNALS_ONLY",
        risk_level="LOW",
        reasons=(),
        evidence_manifest="m",
    )
    schema = _schema(spec, "DecisionResult")
    assert set(schema["properties"]) == set(result.as_dict())
    assert set(schema["required"]) == set(result.as_dict())


def test_decision_is_a_post_that_documents_the_open_steps_conflict(spec: dict[str, Any]) -> None:
    item = spec["paths"]["/sessions/{sessionId}/decision"]
    assert "get" not in item
    responses = item["post"]["responses"]
    assert {"200", "401", "403", "404", "409"} <= set(responses)
    assert "pasos requeridos" in responses["409"]["description"]


def test_selfie_documents_the_document_first_conflict(spec: dict[str, Any]) -> None:
    description = spec["paths"]["/sessions/{sessionId}/selfie"]["post"]["responses"]["409"]
    assert "documento" in description["description"]


def test_review_routes_match_the_handler(spec: dict[str, Any]) -> None:
    case = ReviewCaseView(
        case_id="c",
        session_id="s",
        state="PENDING",
        priority=1,
        reasons=(),
        assigned_to=None,
        sla_due_at=None,
    )
    assert set(_schema(spec, "ReviewCase")["properties"]) == set(case.as_dict())
    resolved = ResolveCaseResult(
        case_id="c", session_id="s", outcome="APPROVED", session_state="DECIDED", resumed=True
    )
    assert set(_schema(spec, "ReviewResolveResult")["properties"]) == set(resolved.as_dict())
    assert set(_schema(spec, "ReviewResolveRequest")["properties"]) == {
        "case_id",
        "outcome",
        "notes_digest",
    }
    assert "ReviewNextRequest" not in spec["components"]["schemas"]
    assert "requestBody" not in spec["paths"]["/reviews:next"]["post"]
    assert "204" in spec["paths"]["/reviews:next"]["post"]["responses"]


def test_review_reason_details_use_the_closed_values_of_the_code(spec: dict[str, Any]) -> None:
    schema = _schema(spec, "ReviewCase")
    assert "reason_details" not in schema["required"]
    item = schema["properties"]["reason_details"]["items"]
    assert set(item["properties"]) == set(ReviewReason("R1").as_dict())
    for name, enum in (
        ("kind", EvidenceKind),
        ("capability", Capability),
        ("field_name", ReviewField),
    ):
        declared = item["properties"][name]["enum"]
        assert set(declared) == {*(member.value for member in enum), None}
        assert len(declared) == len(enum) + 1
    reason = spec["components"]["schemas"]["DecisionResult"]["properties"]["reasons"]["items"]
    assert reason["properties"]["capability"]["type"] == ["string", "null"]


def test_relationship_end_matches_the_request_and_response(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/subjects:relationship-ended"]["post"]
    assert {"200", "400", "401", "403", "404", "409"} == set(operation["responses"])
    assert "parameters" in operation
    assert all("subject" not in str(parameter) for parameter in operation["parameters"])
    request = _schema(spec, "RelationshipEndedRequest")
    assert set(request["required"]) == set(request["properties"]) == {"subject_ref", "ended_at"}
    result = RecordRelationshipEndResult(
        updated=(), unchanged=(), undecided=(), later_relationship=()
    )
    schema = _schema(spec, "RelationshipEndedResult")
    assert set(schema["required"]) == set(schema["properties"]) == set(result.as_dict())


def test_identity_is_not_taken_from_the_request_body(spec: dict[str, Any]) -> None:
    """Ningún cuerpo de petición declara `tenant_id`, `principal` ni `session_id`."""
    for name, schema in spec["components"]["schemas"].items():
        if name.endswith("Request"):
            assert not {"tenant_id", "principal", "session_id"} & set(schema["properties"]), name


def test_liveness_documents_only_statuses_the_code_returns(spec: dict[str, Any]) -> None:
    responses = spec["paths"]["/sessions/{sessionId}/liveness"]["post"]["responses"]
    assert "503" not in responses
    assert "502" in responses


def test_aws_requires_the_api_key_together_with_the_token(spec: dict[str, Any]) -> None:
    assert spec["security"] == [
        {"cognitoBearer": [], "apiKey": []},
        {"googleIdentityToken": []},
    ]
    scheme = spec["components"]["securitySchemes"]["apiKey"]
    assert (scheme["type"], scheme["in"], scheme["name"]) == ("apiKey", "header", "x-api-key")
    open_routes = {
        path
        for path, item in spec["paths"].items()
        for operation in item.values()
        if isinstance(operation, dict) and "security" in operation
    }
    assert open_routes == {"/healthz"}


def test_assigning_a_review_names_both_actions(spec: dict[str, Any]) -> None:
    """La ruta es `POST` (exige `review:resolve`) y el caso de uso exige `review:read`."""
    description = spec["paths"]["/reviews:next"]["post"]["description"]
    assert "`review:read`" in description and "`review:resolve`" in description


def test_routes_that_write_audit_events_document_the_sequence_conflict(
    spec: dict[str, Any],
) -> None:
    """Solo las rutas que escriben en la traza de una sesión existente pueden devolverlo."""
    documented = set()
    for path, item in spec["paths"].items():
        response = item.get("post", {}).get("responses", {}).get("409", {})
        if "$ref" in response:
            response = _resolve(spec, response["$ref"])
        if "`OG_AUDIT_SEQUENCE_CONFLICT`" in response.get("description", ""):
            documented.add(path)
    assert documented == {
        "/sessions/{sessionId}/uploads",
        "/sessions/{sessionId}/artifacts",
        "/sessions/{sessionId}/liveness",
        "/sessions/{sessionId}/selfie",
        "/sessions/{sessionId}/decision",
        "/reviews:next",
        "/reviews:resolve",
        "/subjects:relationship-ended",
    }
