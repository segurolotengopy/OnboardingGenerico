"""Los objetos de valor no aceptan un salto de línea final.

En Python, `$` también coincide antes de un `\\n` final. Un identificador de inquilino con
ese carácter pasaría la validación y llegaría a claves de almacenamiento y de cifrado.
"""

from __future__ import annotations

import pytest

from onboarding_generico.domain.value_objects import CountryCode, ObjectRef, TenantId
from onboarding_generico.errors import ValidationError


@pytest.mark.parametrize("value", ["acme\n", "acme\r\n", "\nacme", "ac\nme"])
def test_tenant_id_rejects_line_breaks(value: str) -> None:
    with pytest.raises(ValidationError):
        TenantId(value)


def test_tenant_id_still_accepts_a_valid_value() -> None:
    assert TenantId("acme-bo").value == "acme-bo"


def test_country_code_rejects_a_trailing_line_break() -> None:
    with pytest.raises(ValidationError):
        CountryCode("BO\n")


def test_object_ref_rejects_a_trailing_line_break_in_the_hash() -> None:
    with pytest.raises(ValidationError):
        ObjectRef(
            uri="mem://bucket/tenants/acme/key",
            bucket="bucket",
            key="tenants/acme/key",
            sha256="a" * 64 + "\n",
        )
