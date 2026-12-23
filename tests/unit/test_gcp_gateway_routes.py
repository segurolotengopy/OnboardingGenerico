"""La pasarela de Google publica exactamente las rutas del contrato y de la aplicación."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from onboarding_generico.container import Container
from onboarding_generico.handlers.gcp import entrypoints as gcp

_ROOT = Path(__file__).resolve().parents[2]
_CONTRACT = _ROOT / "api" / "openapi.yaml"
_MODULE = _ROOT / "infra" / "terraform" / "modules" / "gcp" / "api" / "main.tf"
_METHODS = {"get", "post", "put", "delete", "patch"}


def _terraform() -> str:
    """Contenido sin comentarios de línea: un recurso comentado no cuenta."""
    return re.sub(r"(?m)^\s*#.*$", "", _MODULE.read_text(encoding="utf-8"))


def _template(path: str) -> str:
    """La forma de la ruta, sin el nombre del parámetro (`sessionId` frente a `session_id`)."""
    return re.sub(r"\{[^}]*\}", "{}", path)


def _contract_operations() -> dict[tuple[str, str], str]:
    spec: dict[str, Any] = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))
    operations: dict[tuple[str, str], str] = {}
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method not in _METHODS:
                continue
            # `/healthz` declara la raíz como servidor; el resto cuelga de `/v1`.
            root = operation.get("servers", [{}])[0].get("url") == "/"
            operations[(path if root else f"/v1{path}", method)] = operation["operationId"]
    return operations


def _gateway_operations() -> dict[tuple[str, str], str]:
    text = _terraform()
    posts = re.findall(r'"(/v1/[^"]+)"\s*=\s*\{\s*operation_id\s*=\s*"(\w+)"', text)
    operations = {(path, "post"): operation_id for path, operation_id in posts}
    for path, method, operation_id in re.findall(
        r'"(/[^"]+)"\s*=\s*\{\s*(get|post)\s*=\s*\{\s*operationId\s*=\s*"(\w+)"', text
    ):
        operations[(path, method)] = operation_id
    return operations


@pytest.fixture()
def app(container: Container) -> Iterator[Any]:
    pytest.importorskip("fastapi")
    gcp.reset_container(container)
    yield gcp.create_app()
    gcp.reset_container(None)


def test_the_gateway_publishes_the_routes_of_the_contract() -> None:
    assert _gateway_operations() == _contract_operations()


def test_the_application_registers_the_routes_of_the_contract(app: Any) -> None:
    from fastapi.routing import APIRoute

    registered = {
        (_template(route.path), method.lower())
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    assert registered == {(_template(path), method) for path, method in _contract_operations()}


def test_the_backend_address_is_the_service_url_without_a_path() -> None:
    addresses = re.findall(r"(?m)^\s*address\s*=\s*(.+?)\s*$", _terraform())
    assert addresses
    assert set(addresses) == {"var.composer_service_url"}
    assert _terraform().count("APPEND_PATH_TO_ADDRESS") == len(addresses)


def test_only_the_tenant_token_opens_the_routes() -> None:
    text = _terraform()
    assert "api_key" not in text and "apiKey" not in text
    assert re.findall(r"security\s*=\s*(.+)", text) == ["[{ tenant_jwt = [] }]"]
    for extension, variable in (
        ("x-google-issuer", "var.jwt_issuer"),
        ("x-google-jwks_uri", "var.jwt_jwks_uri"),
        ("x-google-audiences", "var.jwt_audience"),
    ):
        assert re.search(rf'"{extension}"\s*=\s*{re.escape(variable)}', text), extension


def test_the_session_id_parameter_is_declared() -> None:
    text = _terraform()
    assert re.search(r'name\s*=\s*"sessionId"', text)
    assert 'if strcontains(path, "{sessionId}")' in text


def _contract_success_codes() -> dict[str, int]:
    """El código 2xx más bajo de cada ruta POST del contrato."""
    spec: dict[str, Any] = yaml.safe_load(_CONTRACT.read_text(encoding="utf-8"))
    return {
        f"/v1{path}": min(int(code) for code in item["post"]["responses"] if code.startswith("2"))
        for path, item in spec["paths"].items()
        if "post" in item
    }


def _gateway_success_codes() -> dict[str, int]:
    routes = re.findall(r'"(/v1/[^"]+)"\s*=\s*\{[^}]*?success\s*=\s*"(\d{3})"', _terraform())
    return {path: int(code) for path, code in routes}


def test_the_gateway_declares_the_success_codes_of_the_contract() -> None:
    assert _gateway_success_codes() == _contract_success_codes()


def test_the_application_answers_the_success_codes_of_the_gateway(app: Any) -> None:
    from fastapi.routing import APIRoute

    registered = {
        _template(route.path): route.status_code or 200
        for route in app.routes
        if isinstance(route, APIRoute) and "POST" in route.methods
    }
    assert registered == {_template(p): code for p, code in _gateway_success_codes().items()}
