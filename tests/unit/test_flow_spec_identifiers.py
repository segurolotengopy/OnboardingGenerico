"""El analizador y el esquema JSON de la especificación de flujo aplican la misma regla."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from provisioning_support import spec_document

from onboarding_generico.composer.spec import _NAME_RE, _SCOPE_RE, FlowSpec
from onboarding_generico.errors import SpecValidationError

_SCHEMA = json.loads(
    (Path(__file__).parents[2] / "api/schemas/flow-spec.schema.json").read_text(encoding="utf-8")
)
_PROPERTIES = _SCHEMA["properties"]
_STEP = _SCHEMA["$defs"]["step"]["properties"]
_RETRIES = _STEP["retries"]["properties"]


def _matches(rule: dict[str, Any], value: object) -> bool:
    """Subconjunto de JSON Schema que usan los campos comparados."""
    if "$ref" in rule:
        rule = _SCHEMA["$defs"][rule["$ref"].rsplit("/", 1)[-1]]
    if "enum" in rule:
        return value in rule["enum"]
    if rule["type"] == "array":
        return (
            isinstance(value, list)
            and len(value) >= rule.get("minItems", 0)
            and all(_matches(rule["items"], item) for item in value)
        )
    if rule["type"] == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, str) and re.fullmatch(rule["pattern"], value) is not None


_METADATA = _PROPERTIES["metadata"]["properties"]
_RESOLUTION = _PROPERTIES["resolution"]["properties"]

#: campo -> (ruta en el documento, regla del esquema, válidos, inválidos)
_FIELDS: dict[str, tuple[tuple[Any, ...], dict[str, Any], list[Any], list[Any]]] = {
    "name": (
        ("metadata", "name"),
        _METADATA["name"],
        ["ab", "a", "flujo_estandar", "con espacios", "v1.2:MX", "(bo)+", "x" * 128],
        ["", " a", "a ", "a/b", "a#b", "a\n", "a\tb", "básico", "x" * 129, 7, None],
    ),
    "tenant": (
        ("metadata", "tenant"),
        _METADATA["tenant"],
        ["GLOBAL", "acme", "x", "a.b", "a_b", "x" * 63],
        ["", " a", "a:b", "a/b", "a#b", "a\n", "ñ", "x" * 64, 7, None],
    ),
    "version": (
        ("metadata", "version"),
        _METADATA["version"],
        ["0.0.1", "10.20.30"],
        ["1.0", "01.0.0", "v1.0.0", "1.0.0\n", "1.0.1\u0662"],
    ),
    "provider": (
        ("steps", 0, "provider"),
        _STEP["provider"],
        ["p", "claude:primary", "vendor/face", "a#b", "Proveedor Uno", "x" * 128],
        ["", " a", "a ", "a\nb", "á", "x" * 129, 7, None],
    ),
    "fallback_provider": (
        ("steps", 1, "fallback_provider"),
        _STEP["fallback_provider"],
        [[], ["claude:primary", "vendor/face"]],
        [[""], [" a"], ["a\n"], [7]],
    ),
    "step_id": (
        ("steps", 3, "id"),
        _STEP["id"],
        ["ab", "a_1"],
        ["a", "A1", "1a", "a-b", "ab\n"],
    ),
    "countries": (
        ("resolution", "countries"),
        _RESOLUTION["countries"],
        [["BO"], ["*"], ["BO", "MX"]],
        [[], ["bo"], ["BOL"], ["BO\n"]],
    ),
    "document_types": (
        ("resolution", "document_types"),
        _RESOLUTION["document_types"],
        [["PASSPORT"], ["*"]],
        [[], ["PASAPORTE"]],
    ),
    "tiers": (
        ("resolution", "tiers"),
        _RESOLUTION["tiers"],
        [["IAL1"], ["IAL2", "IAL3"], ["*"]],
        [[], ["IAL9"], ["ial2"]],
    ),
    "base_ms": (
        ("steps", 0, "retries"),
        _RETRIES["base_ms"],
        [200],
        ["200", 1.5, True, None],
    ),
}


def _document_with(field: str, value: object) -> dict[str, Any]:
    document = spec_document()
    path = _FIELDS[field][0]
    target: Any = document
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = {"base_ms": value} if field == "base_ms" else value
    return document


def _cases(position: int) -> list[Any]:
    return [
        pytest.param(field, value, id=f"{field}-{value!r:.30}")
        for field, entry in _FIELDS.items()
        for value in entry[position]
    ]


@pytest.mark.parametrize(("field", "value"), _cases(2))
def test_schema_and_parser_accept_the_same_values(field: str, value: object) -> None:
    assert _matches(_FIELDS[field][1], value)
    FlowSpec.parse(_document_with(field, value))


@pytest.mark.parametrize(("field", "value"), _cases(3))
def test_schema_and_parser_reject_the_same_values(field: str, value: object) -> None:
    assert not _matches(_FIELDS[field][1], value)
    with pytest.raises(SpecValidationError):
        FlowSpec.parse(_document_with(field, value))


@pytest.mark.parametrize(
    "capability", ["ocr.document.v1", "ocr.document.v1@^1.4", "ocr.document.v1\n", "ocr_document"]
)
def test_capability_references_agree(capability: str) -> None:
    document = spec_document()
    document["steps"][0]["capability"] = capability
    if _matches(_STEP["capability"], capability):
        FlowSpec.parse(document)
    else:
        with pytest.raises(SpecValidationError):
            FlowSpec.parse(document)


@pytest.mark.parametrize(
    "capability",
    ["ocr.document.v\u0661", "ocr.document.v1@^\u0661.4", "ocr.document.v1@1.\uff14"],
)
def test_a_capability_with_non_ascii_digits_is_rejected(capability: str) -> None:
    document = spec_document()
    document["steps"][0]["capability"] = capability
    with pytest.raises(SpecValidationError):
        FlowSpec.parse(document)


#: Patrones tal como estaban escritos antes de enumerar la puntuación de forma explícita.
_PREVIOUS_PATTERNS = {
    "name": (_NAME_RE, r"""^(?! )[ -"$-.0-~]{1,128}(?<! )$"""),
    "tenant": (_SCOPE_RE, r"""^(?! )[ -"$-.0-9;-~]{1,63}(?<! )$"""),
}

#: Todo el plano básico y una muestra de los planos superiores, hasta el último punto de código.
_CODE_POINTS = (*range(0x10000), *range(0x10000, 0x110000, 0x101), 0x1F600, 0x10FFFF)


@pytest.mark.parametrize("field", sorted(_PREVIOUS_PATTERNS))
def test_identifier_patterns_accept_the_same_characters_as_before(field: str) -> None:
    current, previous_source = _PREVIOUS_PATTERNS[field]
    previous = re.compile(previous_source)
    schema = re.compile(_FIELDS[field][1]["pattern"])
    differences = []
    for code_point in _CODE_POINTS:
        char = chr(code_point)
        # Solo, en medio y en los extremos: las reglas de los espacios dependen de la posición.
        for value in (char, f"a{char}a", f"{char}a", f"a{char}"):
            expected = previous.fullmatch(value) is not None
            if (current.fullmatch(value) is not None) is not expected or (
                schema.fullmatch(value) is not None
            ) is not expected:
                differences.append(f"U+{code_point:04X} en {value!r}")
    assert differences[:10] == []
