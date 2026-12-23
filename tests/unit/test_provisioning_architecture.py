"""Lista cerrada del alta: fronteras que no deben romperse."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "onboarding_generico"

#: Escrituras de aprovisionamiento que no incrementan la revisión (riesgo del plan).
UNVERSIONED_WRITES = {"put_tenant_config", "put_grant", "bind_tenant", "register_provider"}


def _trees(*paths: Path) -> list[tuple[Path, ast.Module]]:
    return [(path, ast.parse(path.read_text(encoding="utf-8"))) for path in paths]


def test_application_and_the_script_use_no_adapter_and_no_private_member() -> None:
    offending: list[str] = []
    paths = [*sorted((PACKAGE / "application").glob("*.py")), ROOT / "scripts" / "provision.py"]
    for path, tree in _trees(*paths):
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [f"{node.module}.{alias.name}" for alias in node.names]
            for name in names:
                if "adapters" in name or any(
                    part.startswith("_") and not part.startswith("__") for part in name.split(".")
                ):
                    offending.append(f"{path.name}: importa {name}")
            if (
                isinstance(node, ast.Attribute)
                and node.attr.startswith("_")
                and not node.attr.startswith("__")
                and not (isinstance(node.value, ast.Name) and node.value.id == "self")
            ):
                offending.append(f"{path.name}: usa {node.attr}")
    assert offending == []


def test_no_new_caller_writes_outside_the_provisioning_operation() -> None:
    callers = {
        path.relative_to(PACKAGE).as_posix()
        for path, tree in _trees(*sorted(PACKAGE.rglob("*.py")))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in UNVERSIONED_WRITES
    }
    assert callers == {"container.py"}  # solo `provision_demo_tenant`


def test_the_api_handlers_do_not_know_the_provisioning_port() -> None:
    for path in (PACKAGE / "handlers").rglob("*.py"):
        assert "provisioning" not in path.read_text(encoding="utf-8").lower(), path.name
