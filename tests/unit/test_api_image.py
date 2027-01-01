"""Endurecimiento de la imagen de la API, comprobado sobre el texto de sus archivos.

No requiere Docker: fija que la imagen no vuelva a traer `curl` ni `pip` y que
el chequeo de salud siga consultando `/healthz` con la biblioteca estándar.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

_DOCKER_DIR = Path(__file__).resolve().parents[2] / "deploy" / "docker"
_HEALTH_URL = "http://127.0.0.1:8080/healthz"
_HEALTH_COMMAND = [
    "python",
    "-c",
    f"import urllib.request; urllib.request.urlopen('{_HEALTH_URL}', timeout=2)",
]


def _instructions() -> str:
    """Dockerfile sin comentarios y con las líneas continuadas ya unidas."""
    text = (_DOCKER_DIR / "Dockerfile.api").read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return re.sub(r"\\\n\s*", "", code)


def _stage(name: str) -> str:
    stages = re.split(r"(?m)^(?=FROM )", _instructions())
    return next(stage for stage in stages if stage.split("\n", 1)[0].endswith(f" AS {name}"))


def test_image_installs_no_system_packages() -> None:
    instructions = _instructions()

    assert "curl" not in instructions
    assert "apt-get" not in instructions


def test_builder_removes_pip_from_the_virtualenv_after_installing() -> None:
    builder = _stage("builder")

    uninstall = builder.index("/opt/venv/bin/pip uninstall -y pip")
    assert uninstall > builder.rindex("/opt/venv/bin/pip install ")


def test_runtime_removes_pip_from_the_base_interpreter() -> None:
    runtime = _stage("runtime")

    assert "RUN /usr/local/bin/python -m pip uninstall -y pip" in runtime
    assert "useradd --create-home --uid 10001 appuser" in runtime
    assert "\nUSER appuser\n" in runtime


def test_runtime_removes_the_bundled_pip_installer() -> None:
    runtime = _stage("runtime")

    # En la misma capa que quita `pip` y sin `-f`, para que una ruta errónea falle.
    assert re.search(
        r"(?m)^RUN /usr/local/bin/python -m pip uninstall -y pip +"
        r"&& rm -r /usr/local/lib/python3\.14/ensurepip +&& ",
        runtime,
    )
    assert runtime.startswith("FROM python:3.14-slim AS runtime")


def test_dockerfile_healthcheck_queries_healthz_with_python() -> None:
    match = re.search(r"(?m)^HEALTHCHECK (.*?)CMD (\[.*\])$", _stage("runtime"))

    assert match is not None
    assert match.group(1).split() == [
        "--interval=30s",
        "--timeout=3s",
        "--start-period=10s",
        "--retries=3",
    ]
    assert json.loads(match.group(2)) == _HEALTH_COMMAND


def test_compose_healthcheck_runs_the_same_command() -> None:
    compose = (_DOCKER_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(r"(?m)^\s+test: (\[.*\])$", compose)

    assert match is not None
    assert json.loads(match.group(1)) == ["CMD", *_HEALTH_COMMAND]
    assert "curl" not in compose
