"""El flujo de imágenes publica las fallas graves con arreglo y bloquea cuando las hay.

Lee `imagenes.yml` y `.trivyignore.yaml` como datos: no construye ni escanea nada.
"""

from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "imagenes.yml"
_IGNOREFILE = _ROOT / ".trivyignore.yaml"

#: Una exclusión nunca sale de un paquete concreto de `site-packages`.
_ONE_PACKAGE = re.compile(r"/opt/venv/lib/python3\.(\*|\d+)/site-packages/[A-Za-z0-9_]+/[^\[{]+")


def _jobs() -> dict[str, Any]:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _trivy_steps() -> list[dict[str, Any]]:
    steps = _jobs()["escanear"]["steps"]
    return [s for s in steps if s.get("uses", "").startswith("aquasecurity/trivy-action@")]


def _scan(output_format: str, exit_code: str | None) -> dict[str, Any]:
    found = [
        s["with"]
        for s in _trivy_steps()
        if s["with"]["format"] == output_format and s["with"].get("exit-code") == exit_code
    ]
    assert len(found) == 1, f"se esperaba un paso {output_format} con exit-code {exit_code}"
    return found[0]


def test_the_sarif_report_holds_only_severe_fixable_findings() -> None:
    options = _scan("sarif", None)
    assert options["severity"] == "CRITICAL,HIGH"
    assert options["limit-severities-for-sarif"] is True
    assert options["ignore-unfixed"] is True
    assert options["trivyignores"] == ".trivyignore.yaml"


def test_the_log_report_lists_unfixed_findings_and_the_gate_fails_on_fixable_ones() -> None:
    for exit_code, ignore_unfixed in (("0", False), ("1", True)):
        options = _scan("table", exit_code)
        assert options["severity"] == "CRITICAL,HIGH"
        assert options["ignore-unfixed"] is ignore_unfixed
        assert options["trivyignores"] == ".trivyignore.yaml"
        assert options["skip-setup-trivy"] is True
        assert options["image-ref"] == _scan("sarif", None)["image-ref"]
    assert len({s["uses"] for s in _trivy_steps()}) == 1


def test_every_exception_is_narrow_justified_and_expires() -> None:
    sections = yaml.safe_load(_IGNOREFILE.read_text(encoding="utf-8"))
    entries = [entry for section in sections.values() for entry in section]
    assert entries
    for entry in entries:
        assert entry["id"]
        assert entry["statement"].strip()
        assert isinstance(entry["expired_at"], datetime.date)
        assert entry["paths"]
        for path in entry["paths"]:
            assert _ONE_PACKAGE.fullmatch(path), f"ruta demasiado amplia: {path}"


def test_every_built_image_goes_through_the_blocking_scan() -> None:
    jobs = _jobs()
    built = {entry["imagen"] for entry in jobs["construir"]["strategy"]["matrix"]["include"]}
    assert built <= set(jobs["escanear"]["strategy"]["matrix"]["imagen"])
    assert _scan("table", "1")
