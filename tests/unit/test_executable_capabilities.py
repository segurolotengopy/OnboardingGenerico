"""`EXECUTABLE_CAPABILITIES` dice la verdad: es lo que los casos de uso ejecutan.

El validador rechaza los pasos de cualquier otra capacidad. Si un caso de uso empieza o deja de
ejecutar una, estas pruebas obligan a actualizar el conjunto.
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path
from typing import Any

import pytest
from test_application import _start, _submit_document, _submit_selfie

from onboarding_generico import application
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import Capability, StepState
from onboarding_generico.domain.session import EXECUTABLE_CAPABILITIES
from onboarding_generico.domain.value_objects import SessionId, TenantId


@pytest.fixture()
def settings(settings: Settings) -> Settings:
    """Con la aprobación automática encendida, para que el cotejo facial cierre en éxito."""
    return dataclasses.replace(settings, document_face_auto_match=True)


def _capabilities_looked_up_as_steps() -> set[Capability]:
    """Las `Capability.X` que los casos de uso pasan a `_find_step` para buscar su paso."""
    found: set[Capability] = set()
    for module in Path(application.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name != "_find_step":
                continue
            found.update(
                Capability[argument.attr]
                for argument in node.args
                if isinstance(argument, ast.Attribute)
                and getattr(argument.value, "id", "") == "Capability"
            )
    return found


def test_the_declared_set_is_what_the_use_cases_look_up() -> None:
    assert _capabilities_looked_up_as_steps() == EXECUTABLE_CAPABILITIES


def test_the_reference_flow_succeeds_in_every_executable_capability(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container).session_id
    _submit_document(container, tenant, upload, session_id)
    _submit_selfie(container, tenant, upload, session_id)
    steps = container.sessions.get(tenant, SessionId(session_id)).steps
    succeeded = {s.capability for s in steps if s.state is StepState.SUCCEEDED}
    assert succeeded == EXECUTABLE_CAPABILITIES
