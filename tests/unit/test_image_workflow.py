"""El flujo de imágenes publica las fallas graves con arreglo y bloquea cuando las hay.

Lee `imagenes.yml` y `.trivyignore.yaml` como datos: no construye ni escanea nada.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "imagenes.yml"
_IGNOREFILE = _ROOT / ".trivyignore.yaml"

#: Ninguna excepción puede vencer más allá de 180 días de esta fecha. Renovarlas
#: exige cambiar la fecha aquí, en el mismo PR.
_EXCEPTIONS_REVIEWED_ON = datetime.date(2027, 1, 1)
_LONGEST_EXCEPTION = datetime.timedelta(days=180)

#: Una exclusión nunca sale de un paquete concreto de `site-packages`.
_ONE_PACKAGE = re.compile(r"/opt/venv/lib/python3\.(\*|\d+)/site-packages/[A-Za-z0-9_]+/[^\[{]+")


def _workflow() -> dict[Any, Any]:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict[str, Any]:
    return _workflow()["jobs"]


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
        assert entry["expired_at"] <= _EXCEPTIONS_REVIEWED_ON + _LONGEST_EXCEPTION
        assert entry["paths"]
        for path in entry["paths"]:
            assert _ONE_PACKAGE.fullmatch(path), f"ruta demasiado amplia: {path}"


def test_every_built_image_goes_through_the_blocking_scan() -> None:
    jobs = _jobs()
    built = {entry["imagen"] for entry in jobs["construir"]["strategy"]["matrix"]["include"]}
    assert built <= set(jobs["escanear"]["strategy"]["matrix"]["imagen"])
    assert _scan("table", "1")


def test_the_published_image_is_rescanned_on_a_schedule() -> None:
    # PyYAML lee la clave `on` como el booleano `True`.
    assert _workflow()[True]["schedule"][0]["cron"]
    jobs = _jobs()
    assert jobs["construir"]["if"] == "github.event_name != 'schedule'"
    assert jobs["escanear"]["needs"] == "construir"
    assert jobs["escanear"]["if"] == (
        "${{ !cancelled() && github.event_name != 'pull_request' && "
        "(needs.construir.result == 'success' || github.event_name == 'schedule') }}"
    )
    labels = [
        s["env"]["ETIQUETA"] for s in jobs["escanear"]["steps"] if "ETIQUETA" in s.get("env", {})
    ]
    assert labels == [
        "${{ github.event_name == 'schedule' && 'main' || format('sha-{0}', github.sha) }}"
    ]


def test_the_gate_cannot_be_ignored() -> None:
    job = _jobs()["escanear"]
    assert "continue-on-error" not in job
    assert not [step for step in job["steps"] if "continue-on-error" in step]
    gates = [s for s in job["steps"] if s.get("with", {}).get("exit-code") == "1"]
    assert len(gates) == 1
    assert "if" not in gates[0]


def test_only_the_build_job_can_publish_packages() -> None:
    assert _workflow()["permissions"] == {"contents": "read"}
    jobs = _jobs()
    assert jobs["construir"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["escanear"]["permissions"] == {"contents": "read", "security-events": "write"}


def _summary_step() -> dict[str, Any]:
    steps = _jobs()["escanear"]["steps"]
    return next(s for s in steps if s.get("name") == "Resumen de fallas graves")


def test_the_summary_reads_a_json_report_of_all_severe_findings() -> None:
    options = _scan("json", "0")
    assert options["output"] == "trivy-report.json"
    assert options["severity"] == "CRITICAL,HIGH"
    assert options["ignore-unfixed"] is False
    assert options["trivyignores"] == ".trivyignore.yaml"
    assert options["skip-setup-trivy"] is True
    assert options["image-ref"] == _scan("sarif", None)["image-ref"]
    assert _summary_step()["if"].startswith("always()")
    assert "${{" not in _summary_step()["run"]


@pytest.mark.skipif(not (shutil.which("jq") and shutil.which("bash")), reason="sin jq o bash")
@pytest.mark.parametrize("unfixed_critical", [0, 2])
def test_the_summary_counts_and_warns_about_unfixed_critical_findings(
    tmp_path: Path, unfixed_critical: int
) -> None:
    findings = [
        {"Severity": "CRITICAL", "FixedVersion": "1.0"},
        {"Severity": "HIGH", "FixedVersion": ""},
        *[{"Severity": "CRITICAL"}] * unfixed_critical,
    ]
    report = {"Results": [{"Vulnerabilities": findings}, {}]}
    (tmp_path / "trivy-report.json").write_text(json.dumps(report), encoding="utf-8")
    summary = tmp_path / "summary.md"

    done = subprocess.run(  # noqa: S603 - guion del propio repositorio
        ["bash", "-eo", "pipefail", "-c", _summary_step()["run"]],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={**os.environ, "NOMBRE": "api", "GITHUB_STEP_SUMMARY": str(summary)},
    )

    text = summary.read_text(encoding="utf-8")
    assert f"| CRITICAL | 1 | {unfixed_critical} |" in text
    assert "| HIGH | 0 | 1 |" in text
    assert ("::warning::" in done.stdout) is (unfixed_critical > 0)
