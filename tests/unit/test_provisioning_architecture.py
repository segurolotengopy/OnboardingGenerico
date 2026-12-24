"""Lista cerrada del alta: fronteras que no deben romperse."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "onboarding_generico"

#: Escrituras que no incrementan la revisión (riesgo del plan) y quién puede llamarlas hoy.
UNVERSIONED_WRITES = {"put_tenant_config", "put_grant", "bind_tenant", "register_provider"}
#: `publish` también nombra al registro en memoria y al bus de eventos: se fija quién lo usa.
PUBLISH_CALLERS = {
    "src/onboarding_generico/adapters/gcp/orchestration.py",
    "src/onboarding_generico/adapters/inmemory/orchestration.py",
    "src/onboarding_generico/application/resolve_decision.py",
    "src/onboarding_generico/composer/registry.py",
    "src/onboarding_generico/composer/spec_loading.py",
}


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


def _callers(names: set[str]) -> set[str]:
    paths = [*sorted(PACKAGE.rglob("*.py")), *sorted((ROOT / "scripts").rglob("*.py"))]
    return {
        path.relative_to(ROOT).as_posix()
        for path, tree in _trees(*paths)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in names
    }


def test_no_new_caller_writes_outside_the_provisioning_operation() -> None:
    # Solo `provision_demo_tenant`.
    assert _callers(UNVERSIONED_WRITES) == {"src/onboarding_generico/container.py"}
    assert _callers({"publish"}) == PUBLISH_CALLERS


_GCP = PACKAGE / "adapters" / "gcp"
#: Las únicas funciones que piden el cliente de escritura de la base de plataforma.
_PLATFORM_WRITERS = {
    "persistence.py": {"register_provider", "bind_tenant", "publish"},
    "tenant_config.py": {"put_tenant_config", "put_grant"},
}


def _functions_calling(names: set[str]) -> dict[str, list[ast.FunctionDef]]:
    found: dict[str, list[ast.FunctionDef]] = {}
    for path, tree in _trees(*sorted(_GCP.glob("*.py"))):
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef) and any(
                isinstance(node, ast.Call)
                and getattr(node.func, "attr", getattr(node.func, "id", "")) in names
                for node in ast.walk(function)
            ):
                found.setdefault(path.name, []).append(function)
    return found


def test_only_the_provisioning_writes_ask_for_the_platform_writer() -> None:
    callers = _functions_calling({"_platform_writer", "_writer"})
    assert {
        name: {function.name for function in functions} for name, functions in callers.items()
    } == _PLATFORM_WRITERS


def test_a_platform_reader_never_writes() -> None:
    readers = _functions_calling({"_platform_reader", "_reader", "_tenant_document"})
    assert set(readers) == {"persistence.py", "tenant_config.py"}
    offending = [
        f"{name}: {function.name} llama a {node.func.attr}"
        for name, functions in readers.items()
        for function in functions
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"set", "create", "update", "delete"}
    ]
    assert offending == []


def test_only_the_platform_adapters_name_the_platform_database() -> None:
    users = {
        path.relative_to(PACKAGE).as_posix()
        for path, tree in _trees(*sorted(PACKAGE.rglob("*.py")))
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == "firestore_platform_database")
        or (
            isinstance(node, ast.AnnAssign)
            and getattr(node.target, "id", "") == "firestore_platform_database"
        )
    }
    assert users == {
        "config.py",
        "adapters/gcp/persistence.py",
        "adapters/gcp/tenant_config.py",
        "adapters/gcp/provisioning.py",
    }


def test_the_api_handlers_do_not_know_the_provisioning_port() -> None:
    for path in (PACKAGE / "handlers").rglob("*.py"):
        assert "provisioning" not in path.read_text(encoding="utf-8").lower(), path.name
