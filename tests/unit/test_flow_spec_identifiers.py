"""Los identificadores de una especificación de flujo se escriben en ASCII."""

from __future__ import annotations

import pytest
from provisioning_support import spec_document

from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.errors import SpecValidationError


@pytest.mark.parametrize("version", ["1.0.1\u0662", "\u0661.0.0", "1.\uff12.0"])
def test_a_version_with_non_ascii_digits_is_rejected(version: str) -> None:
    with pytest.raises(SpecValidationError):
        FlowSpec.parse(spec_document(version=version))


@pytest.mark.parametrize(
    "capability",
    ["ocr.document.v\u0661", "ocr.document.v1@^\u0661.4", "ocr.document.v1@1.\uff14"],
)
def test_a_capability_with_non_ascii_digits_is_rejected(capability: str) -> None:
    document = spec_document()
    document["steps"][0]["capability"] = capability
    with pytest.raises(SpecValidationError):
        FlowSpec.parse(document)
