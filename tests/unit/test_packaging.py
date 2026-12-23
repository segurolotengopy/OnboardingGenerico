"""Empaquetado de las funciones de AWS: estructura del zip e imagen de contenedor."""

from __future__ import annotations

import ast
import importlib.util
import re
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
HANDLERS = ROOT / "src/onboarding_generico/handlers/aws/lambda_handlers.py"
DOCKERFILE = ROOT / "deploy/docker/Dockerfile.lambda"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load("build_lambda_zip")


@pytest.fixture()
def deps(tmp_path: Path) -> Path:
    """Directorio de dependencias simulado: nada se descarga."""
    base = tmp_path / "deps"
    for name in (
        "boto3/__init__.py",
        "boto3/__pycache__/x.cpython-314.pyc",
        "jwt/__init__.py",
        "cryptography/__init__.py",
        "cryptography-1.dist-info/METADATA",
        "cryptography-1.dist-info/RECORD",
        "bin/jp.py",
    ):
        path = base / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
    return base


def test_the_zip_holds_the_package_and_the_dependencies(deps: Path, tmp_path: Path) -> None:
    output = tmp_path / "out.zip"
    names = builder.build_zip(deps, output)

    source = ROOT / "src/onboarding_generico"
    modules = {
        f"onboarding_generico/{p.relative_to(source).as_posix()}" for p in source.rglob("*.py")
    }
    assert modules <= set(names)
    assert {"boto3/__init__.py", "jwt/__init__.py", "cryptography/__init__.py"} <= set(names)
    assert "cryptography-1.dist-info/METADATA" in names
    assert not [n for n in names if "__pycache__" in n or n.startswith(("bin/", "src/", "tests/"))]
    assert "cryptography-1.dist-info/RECORD" not in names
    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == names == sorted(names)


def test_the_zip_is_reproducible(deps: Path, tmp_path: Path) -> None:
    builder.build_zip(deps, tmp_path / "a.zip")
    (deps / "jwt/__init__.py").touch()
    builder.build_zip(deps, tmp_path / "b.zip")
    assert (tmp_path / "a.zip").read_bytes() == (tmp_path / "b.zip").read_bytes()


def test_the_dependencies_cannot_shadow_the_package(deps: Path, tmp_path: Path) -> None:
    (deps / "onboarding_generico").mkdir()
    (deps / "onboarding_generico/__init__.py").write_text("", encoding="utf-8")
    with pytest.raises(builder.BuildError):
        builder.build_zip(deps, tmp_path / "out.zip")


def test_the_target_comes_from_terraform(tmp_path: Path) -> None:
    version, architecture = builder.terraform_target()
    command = builder.pip_command(tmp_path, version, architecture)
    assert command[command.index("--python-version") + 1] == version
    assert f"manylinux2014_{builder.PLATFORMS[architecture]}" in command
    assert set(builder.aws_requirements()) <= set(command)


def test_an_environment_override_stops_the_build(tmp_path: Path) -> None:
    module = tmp_path / "infra/terraform/modules/aws/compute"
    module.mkdir(parents=True)
    (module / "variables.tf").write_text(
        'variable "python_runtime" {\n  default = "python3.14"\n}\n'
        'variable "zip_architecture" {\n  default = "arm64"\n}\n',
        encoding="utf-8",
    )
    assert builder.terraform_target(tmp_path) == ("3.14", "arm64")
    env = tmp_path / "infra/terraform/envs/dev"
    env.mkdir(parents=True)
    (env / "main.tf").write_text('  zip_architecture = "x86_64"\n', encoding="utf-8")
    with pytest.raises(builder.BuildError):
        builder.terraform_target(tmp_path)


def test_the_dockerfile_points_to_a_real_handler() -> None:
    tree = ast.parse(HANDLERS.read_text(encoding="utf-8"))
    functions = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    text = DOCKERFILE.read_text(encoding="utf-8")

    named = re.findall(r"^ARG HANDLER=(\w+)$", text, re.M)
    named += re.findall(r"--build-arg HANDLER=(\w+)", text)
    assert named and set(named) <= functions
    assert "from onboarding_generico.handlers.aws.lambda_handlers import %s as handler" in text
    assert 'CMD ["app.handler"]' in text


def test_the_dockerfile_installs_only_the_aws_extra() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    runtime = builder.terraform_target()[0]
    assert set(re.findall(r"^FROM (\S+)", text, re.M)) == {
        f"public.ecr.aws/lambda/python:{runtime}"
    }
    assert re.findall(r'"\.\[([^\]]*)\]"', text) == ["aws"]
