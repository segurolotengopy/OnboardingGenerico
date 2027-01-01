"""Los análisis estáticos bloquean la integración y toda excepción lleva su motivo.

Lee `seguridad.yml` y los archivos de `infra/` como texto y datos: no ejecuta Bandit ni Checkov.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "seguridad.yml"
_INFRA = _ROOT / "infra"

_SKIP = re.compile(r"checkov:skip=([A-Za-z0-9_]+)(?::(.*))?")


def _steps() -> list[dict[str, Any]]:
    jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    return [step for job in jobs.values() for step in job["steps"]]


def test_no_static_analysis_step_swallows_its_findings() -> None:
    steps = _steps()
    assert any(s.get("uses", "").startswith("bridgecrewio/checkov-action@") for s in steps)
    assert any("bandit -r" in s.get("run", "") for s in steps)
    for step in steps:
        assert str(step.get("with", {}).get("soft_fail", False)).lower() != "true"
        assert "--exit-zero" not in step.get("run", "")


def test_every_checkov_skip_states_a_reason() -> None:
    skips: list[tuple[str, str]] = []
    for path in sorted(_INFRA.rglob("*")):
        if not path.is_file() or ".terraform" in path.parts:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if match := _SKIP.search(line):
                where = f"{path.relative_to(_ROOT)}:{number}"
                skips.append((where, (match.group(2) or "").strip()))
    assert skips, "no se encontró ninguna excepción: revisar el patrón"
    short = [where for where, reason in skips if len(reason) < 20]
    assert not short, f"excepciones sin motivo suficiente: {short}"
