"""La ruta del aviso de fin de relación en Terraform, con la autorización de las demás."""

from __future__ import annotations

import re
from pathlib import Path

_MODULES = Path(__file__).resolve().parents[2] / "infra" / "terraform" / "modules"
_ROUTE = "subjects:relationship-ended"


def _module(cloud: str) -> str:
    """Contenido sin comentarios de línea: un recurso comentado no cuenta."""
    text = (_MODULES / cloud / "api" / "main.tf").read_text(encoding="utf-8")
    return re.sub(r"(?m)^\s*#.*$", "", text)


def test_aws_publishes_the_route_as_a_root_resource_with_a_post() -> None:
    text = _module("aws")

    roots = re.search(r'"root" \{\s*for_each = toset\(\[(.*?)\]\)', text, re.DOTALL)
    assert roots and f'"{_ROUTE}"' in roots.group(1)
    routes = re.search(r"post_routes = merge\((.*?)\n  \)", text, re.DOTALL)
    assert routes
    assert f'"{_ROUTE}" = aws_api_gateway_resource.root["{_ROUTE}"].id' in routes.group(1)


def test_aws_protects_it_like_the_other_routes() -> None:
    """Un solo método para todas las rutas POST: token y clave de API."""
    text = _module("aws")

    assert text.count('resource "aws_api_gateway_method" "post"') == 1
    method = text.split('resource "aws_api_gateway_method" "post"')[1].split("\n}\n")[0]
    assert "for_each = local.post_routes" in method
    assert 'authorization = "CUSTOM"' in method
    assert re.search(r"api_key_required\s*=\s*true", method)


def test_gcp_publishes_it_under_the_tenant_token() -> None:
    text = _module("gcp")

    assert re.search(
        rf'"/v1/{_ROUTE}"\s*=\s*\{{ operation_id = "recordRelationshipEnd", success = "200" \}}',
        text,
    )
    assert "for path, route in local.post_routes" in text
    assert re.findall(r"security\s*=\s*(.+)", text) == ["[{ tenant_jwt = [] }]"]
