#!/usr/bin/env python3
"""Arma el paquete zip de las funciones Lambda que llevan firma de código (ADR-0018).

Hay dos variantes. `base` contiene el paquete y las dependencias del extra `aws`. `vision` suma
el extra `aws-vision` (OpenCV y numpy) y es solo para las funciones que miden la calidad de la
foto del documento (`vision_handlers` en el módulo de Terraform). En ambas, cada función elige su
manejador con `handler` (`onboarding_generico.handlers.aws.lambda_handlers.<nombre>`).

La versión de Python y la arquitectura se leen de los valores por defecto del módulo
`infra/terraform/modules/aws/compute`. Si un entorno los sobrescribe, el script se detiene.

Las dependencias salen solo de `deploy/lambda/requirements-aws-<arquitectura>.txt` (o
`requirements-aws-vision-<arquitectura>.txt`), con
versiones fijas y hashes (`--require-hashes`): lo que se firma es lo que se revisó. El zip es
reproducible: con las mismas entradas da los mismos bytes. El artefacto se firma después con
AWS Signer (guía 16, sección 4.5.1).

Para actualizar las restricciones (por ejemplo, al cambiar el extra `aws`), desde
`deploy/lambda/`:

    uv pip compile ../../pyproject.toml --extra aws --generate-hashes --python-version 3.14 \
        --python-platform aarch64-manylinux_2_34 --only-binary :all: --no-header \
        --output-file requirements-aws-arm64.txt

y después, con las versiones compartidas fijadas por el archivo anterior:

    uv pip compile ../../pyproject.toml --extra aws --extra aws-vision \\
        --constraint requirements-aws-arm64.txt --generate-hashes --python-version 3.14 \\
        --python-platform aarch64-manylinux_2_34 --only-binary :all: --no-header \\
        --output-file requirements-aws-vision-arm64.txt

Uso:
    python scripts/build_lambda_zip.py --output dist/lambda/onboarding-aws.zip
    python scripts/build_lambda_zip.py --variant vision  # dist/lambda/onboarding-aws-vision.zip
    python scripts/build_lambda_zip.py --deps-dir DIR   # solo pruebas: sin red ni hashes
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = "onboarding_generico"

#: Límite de Lambda para el paquete descomprimido, capas incluidas (250 MB). Fuente:
#: https://docs.aws.amazon.com/lambda/latest/dg/gettingstarted-limits.html
MAX_UNZIPPED_BYTES = 262_144_000

#: Variante -> extras de `pyproject.toml`, prefijo de las restricciones y nombre del zip.
VARIANTS: dict[str, tuple[tuple[str, ...], str, str]] = {
    "base": (("aws",), "requirements-aws", "onboarding-aws.zip"),
    "vision": (("aws", "aws-vision"), "requirements-aws-vision", "onboarding-aws-vision.zip"),
}

#: Etiquetas de rueda admitidas por el runtime (Amazon Linux 2023, glibc 2.34).
PLATFORMS = {
    "arm64": "aarch64",
    "x86_64": "x86_64",
}
MANYLINUX = ("manylinux2014", "manylinux_2_28", "manylinux_2_34")


class BuildError(Exception):
    """El paquete no se puede armar de forma correcta."""


def terraform_target(root: Path = ROOT) -> tuple[str, str]:
    """`(versión de Python, arquitectura)` de las funciones zip, según Terraform."""
    infra = root / "infra" / "terraform"
    variables = (infra / "modules" / "aws" / "compute" / "variables.tf").read_text("utf-8")

    def default_of(name: str) -> str:
        match = re.search(rf'variable "{name}" \{{[^}}]*?\bdefault\s*=\s*"([^"]+)"', variables)
        if match is None:
            raise BuildError(f"Terraform no declara un valor por defecto para '{name}'")
        return match.group(1)

    runtime = default_of("python_runtime")
    architecture = default_of("zip_architecture")
    for main in sorted(infra.glob("envs/*/*.tf")):
        if re.search(r"^\s*(python_runtime|zip_architecture)\s*=", main.read_text("utf-8"), re.M):
            raise BuildError(
                f"{main.relative_to(root)} sobrescribe el runtime o la arquitectura: "
                "este script solo lee los valores por defecto del módulo"
            )
    if not runtime.startswith("python") or architecture not in PLATFORMS:
        raise BuildError(f"runtime o arquitectura no admitidos: {runtime}, {architecture}")
    return runtime.removeprefix("python"), architecture


def aws_requirements(root: Path = ROOT, variant: str = "base") -> list[str]:
    """Dependencias de ejecución: las básicas más los extras de la variante."""
    project = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]
    extras = VARIANTS[variant][0]
    optional = project["optional-dependencies"]
    return [*project.get("dependencies", []), *(r for extra in extras for r in optional[extra])]


def requirements_file(architecture: str, root: Path = ROOT, variant: str = "base") -> Path:
    """Restricciones con hashes de la arquitectura. Sin ellas no se descarga nada."""
    path = root / "deploy" / "lambda" / f"{VARIANTS[variant][1]}-{architecture}.txt"
    if not path.is_file():
        raise BuildError(
            f"falta {path.relative_to(root)}: genérelo con `uv pip compile --generate-hashes` "
            "(ver la ayuda de este script)"
        )
    return path


def pip_command(
    target: Path, python_version: str, architecture: str, variant: str = "base"
) -> list[str]:
    """Instalación de ruedas binarias para el runtime de destino, no para este equipo."""
    command = [sys.executable, "-m", "pip", "install", "--target", str(target)]
    for tag in MANYLINUX:
        command += ["--platform", f"{tag}_{PLATFORMS[architecture]}"]
    command += ["--implementation", "cp", "--python-version", python_version]
    command += ["--only-binary=:all:", "--disable-pip-version-check"]
    lock = requirements_file(architecture, variant=variant)
    return [*command, "--require-hashes", "--requirement", str(lock)]


def _included(relative: Path) -> bool:
    # `bin/` y `RECORD` llevan rutas del intérprete local: romperían la reproducibilidad.
    return not (
        "__pycache__" in relative.parts
        or relative.suffix == ".pyc"
        or relative.parts[0] == "bin"
        or (relative.name == "RECORD" and relative.parent.name.endswith(".dist-info"))
    )


def _files(base: Path) -> dict[str, Path]:
    return {
        path.relative_to(base).as_posix(): path
        for path in base.rglob("*")
        if path.is_file() and _included(path.relative_to(base))
    }


def build_zip(deps_dir: Path, output: Path, root: Path = ROOT) -> list[str]:
    """Escribe el zip y devuelve sus entradas, en orden."""
    if not deps_dir.is_dir():
        raise BuildError(f"no existe el directorio de dependencias: {deps_dir}")
    entries = _files(deps_dir)
    source = _files(root / "src" / PACKAGE)
    if any(name.split("/", 1)[0] == PACKAGE for name in entries):
        raise BuildError(f"el directorio de dependencias ya contiene '{PACKAGE}'")
    entries.update({f"{PACKAGE}/{name}": path for name, path in source.items()})

    size = sum(path.stat().st_size for path in entries.values())
    if size > MAX_UNZIPPED_BYTES:
        raise BuildError(f"el paquete descomprimido ({size} bytes) supera el límite de Lambda")

    output.parent.mkdir(parents=True, exist_ok=True)
    names = sorted(entries)
    with zipfile.ZipFile(output, "w") as archive:
        for name in names:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, entries[name].read_bytes(), compresslevel=9)
    return names


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="base")
    parser.add_argument("--output", type=Path, help="Por defecto, dist/lambda/<nombre>.zip")
    parser.add_argument(
        "--deps-dir",
        type=Path,
        help="Solo pruebas: dependencias ya instaladas, sin comprobar hashes.",
    )
    args = parser.parse_args(argv)
    output = args.output or ROOT / "dist/lambda" / VARIANTS[args.variant][2]

    try:
        python_version, architecture = terraform_target()
        print(f"Destino según Terraform: Python {python_version}, {architecture}")
        if args.deps_dir is not None:
            print(
                "AVISO: --deps-dir no comprueba hashes: no firme ni publique este zip.",
                file=sys.stderr,
            )
            names = build_zip(args.deps_dir, output)
        else:
            with tempfile.TemporaryDirectory() as temporary:
                deps = Path(temporary)
                subprocess.run(  # noqa: S603 - argumentos propios, sin shell
                    pip_command(deps, python_version, architecture, args.variant), check=True
                )
                names = build_zip(deps, output)
    except (BuildError, subprocess.CalledProcessError) as error:
        print(f"No se pudo armar el paquete: {error}", file=sys.stderr)
        return 1

    print(f"{output}: {len(names)} archivos, {output.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
