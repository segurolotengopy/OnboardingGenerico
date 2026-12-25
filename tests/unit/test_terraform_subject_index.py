"""Los índices por titular y por vencimiento de la tabla `core` que consulta el adaptador.

Pruebas de texto sobre `infra/terraform`: no ejecutan Terraform ni llaman a ninguna nube.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_MODULES = Path(__file__).resolve().parents[2] / "infra" / "terraform" / "modules" / "aws"
_DATA = (_MODULES / "data" / "main.tf").read_text(encoding="utf-8")


def test_gsi4_is_keys_only() -> None:
    (block,) = re.findall(r'\{[^{}]*name\s*=\s*"GSI4"[^{}]*\}', _DATA)
    fields = dict(re.findall(r'^\s*(\w+)\s*=\s*"?([\w-]+)"?\s*$', block, flags=re.MULTILINE))
    assert fields == {
        "name": "GSI4",
        "hash_key": "GSI4PK",
        "range_key": "GSI4SK",
        "projection_type": "KEYS_ONLY",
        "non_key_attributes": "null",
    }


def test_gsi5_is_keys_only() -> None:
    (block,) = re.findall(r'\{[^{}]*name\s*=\s*"GSI5"[^{}]*\}', _DATA)
    fields = dict(re.findall(r'^\s*(\w+)\s*=\s*"?([\w-]+)"?\s*$', block, flags=re.MULTILINE))
    assert fields == {
        "name": "GSI5",
        "hash_key": "GSI5PK",
        "range_key": "GSI5SK",
        "projection_type": "KEYS_ONLY",
        "non_key_attributes": "null",
    }


@pytest.mark.parametrize("attribute", ["GSI4PK", "GSI4SK", "GSI5PK", "GSI5SK"])
def test_index_attributes_are_declared_as_strings(attribute: str) -> None:
    assert re.search(rf'\{{ name = "{attribute}", type = "S" \}}', _DATA)


def test_both_core_tables_build_their_indexes_from_the_shared_list() -> None:
    assert _DATA.count("for_each = local.core_gsis") == 2
    assert _DATA.count("for_each = local.core_attributes") == 2


@pytest.mark.parametrize(
    ("module", "document"), [("compute", "api"), ("gdpr", "purge")], ids=["api", "purga"]
)
def test_the_api_and_purge_roles_can_query_the_indexes(module: str, document: str) -> None:
    text = (_MODULES / module / "main.tf").read_text(encoding="utf-8")
    start = text.index(f'data "aws_iam_policy_document" "{document}" {{')
    body = text[start : text.index("\n}\n", start)]
    assert re.search(
        r'"dynamodb:Query",.*?"\$\{var\.core_table_arn\}/index/\*"', body, flags=re.DOTALL
    )
