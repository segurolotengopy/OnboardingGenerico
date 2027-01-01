"""Los análisis estáticos hacen fallar el trabajo y toda excepción lleva su motivo.

Lee los flujos y los archivos `*.tf` de `infra/` como texto y datos: no ejecuta Bandit ni Checkov.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _ROOT / ".github" / "workflows" / "seguridad.yml"
_CI = _ROOT / ".github" / "workflows" / "ci.yml"
_INFRA = _ROOT / "infra"

#: Las mismas formas que reconoce Checkov (`COMMENT_REGEX` en
#: `checkov/common/comment/enum.py`).
_SKIP = re.compile(
    r"(?:checkov|bridgecrew|cortex):skip= *([A-Za-z_\d-]+(?:,[A-Za-z_\d-]+)*)?(?::(.*))?"
)

#: Excepciones vigentes de Checkov: un par (archivo, control) por cada `checkov:skip`,
#: repetido si el control se omite en varios recursos. Ordenada.
_ACCEPTED_SKIPS = [
    ("infra/terraform/modules/aws/api/main.tf", "CKV2_AWS_31"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV2_AWS_51"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV2_AWS_70"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV2_AWS_77"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV_AWS_120"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV_AWS_225"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV_AWS_338"),
    ("infra/terraform/modules/aws/api/main.tf", "CKV_AWS_59"),
    ("infra/terraform/modules/aws/compute/main.tf", "CKV_AWS_116"),
    ("infra/terraform/modules/aws/compute/main.tf", "CKV_AWS_116"),
    ("infra/terraform/modules/aws/compute/main.tf", "CKV_AWS_116"),
    ("infra/terraform/modules/aws/compute/main.tf", "CKV_AWS_272"),
    ("infra/terraform/modules/aws/data/main.tf", "CKV_AWS_28"),
    ("infra/terraform/modules/aws/data/main.tf", "CKV_AWS_28"),
    ("infra/terraform/modules/aws/data/main.tf", "CKV_AWS_28"),
    ("infra/terraform/modules/aws/data/main.tf", "CKV_AWS_28"),
    ("infra/terraform/modules/aws/data/main.tf", "CKV_AWS_28"),
    ("infra/terraform/modules/aws/gdpr/main.tf", "CKV_AWS_297"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_109"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_109"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_111"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_111"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_356"),
    ("infra/terraform/modules/aws/kms/main.tf", "CKV_AWS_356"),
    ("infra/terraform/modules/aws/networking/main.tf", "CKV2_AWS_11"),
    ("infra/terraform/modules/aws/networking/main.tf", "CKV2_AWS_5"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV2_AWS_6"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV2_AWS_62"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV2_AWS_62"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_144"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_144"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_145"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_18"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_18"),
    ("infra/terraform/modules/aws/storage/main.tf", "CKV_AWS_21"),
    ("infra/terraform/modules/gcp/kms/main.tf", "CKV_GCP_43"),
    ("infra/terraform/modules/gcp/kms/main.tf", "CKV_GCP_43"),
    ("infra/terraform/modules/gcp/storage/main.tf", "CKV_GCP_62"),
    ("infra/terraform/modules/gcp/storage/main.tf", "CKV_GCP_62"),
    ("infra/terraform/modules/gcp/storage/main.tf", "CKV_GCP_78"),
]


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


def _skips() -> list[tuple[str, int, str, str]]:
    """Excepciones escritas en los `*.tf`: archivo, línea, control y motivo."""
    found: list[tuple[str, int, str, str]] = []
    for path in sorted(_INFRA.rglob("*.tf")):
        if not path.is_file() or ".terraform" in path.parts:
            continue
        name = path.relative_to(_ROOT).as_posix()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if match := _SKIP.search(line):
                reason = (match.group(2) or "").strip()
                for check in (match.group(1) or "").split(","):
                    found.append((name, number, check, reason))
    return found


def test_the_set_of_checkov_skips_is_the_accepted_one() -> None:
    current = Counter((name, check) for name, _, check, _ in _skips())
    accepted = Counter(_ACCEPTED_SKIPS)
    extra = sorted((current - accepted).elements())
    missing = sorted((accepted - current).elements())
    assert not extra and not missing, (
        "las excepciones de Checkov cambiaron; actualice _ACCEPTED_SKIPS en el mismo PR. "
        f"Sobran (en infra y no en la lista): {extra}. "
        f"Faltan (en la lista y no en infra): {missing}."
    )


def test_every_checkov_skip_states_a_reason() -> None:
    skips = _skips()
    assert skips, "no se encontró ninguna excepción: revisar el patrón"
    short = [f"{name}:{number}" for name, number, _, reason in skips if len(reason) < 20]
    assert not short, f"excepciones sin motivo suficiente: {short}"


def test_checkov_uploads_only_the_report_without_skips() -> None:
    uploads = [
        step["with"]["sarif_file"]
        for step in _steps()
        if step.get("uses", "").startswith("github/codeql-action/upload-sarif@")
    ]
    assert sorted(uploads) == ["bandit.sarif", "checkov-active.sarif"]
    assert any("checkov.sarif > checkov-active.sarif" in s.get("run", "") for s in _steps())


def test_bandit_is_pinned_to_an_exact_version() -> None:
    installs = [
        s["run"] for s in _steps() if "pip install" in s.get("run", "") and "bandit" in s["run"]
    ]
    assert len(installs) == 1
    assert re.search(r"bandit\[toml,sarif\]==\d+\.\d+\.\d+", installs[0])


def test_ci_installs_opencv_for_the_memory_peak_test() -> None:
    steps = yaml.safe_load(_CI.read_text(encoding="utf-8"))["jobs"]["pruebas"]["steps"]
    script = "\n".join(step.get("run", "") for step in steps)
    extras = re.search(r'pip install -e "\.\[([^\]]+)\]"', script)
    assert extras is not None
    assert "aws-vision" in extras.group(1).split(",")


def test_the_checkov_filter_keeps_only_the_findings_without_skips() -> None:
    if not shutil.which("jq"):
        pytest.skip("jq no está instalado: no se puede ejecutar el filtro del flujo")
    scripts = [s["run"] for s in _steps() if "checkov-active.sarif" in s.get("run", "")]
    assert len(scripts) == 1
    program, expression, *rest = shlex.split(scripts[0])
    assert program == "jq"
    assert rest == ["checkov.sarif", ">", "checkov-active.sarif"]
    active = {"ruleId": "activo"}
    skipped = {"ruleId": "suprimido", "suppressions": [{"kind": "inSource"}]}

    done = subprocess.run(  # noqa: S603 - filtro del propio repositorio
        ["jq", expression],  # noqa: S607
        input=json.dumps({"runs": [{"results": [skipped, active]}]}),
        capture_output=True,
        text=True,
        check=True,
    )

    assert json.loads(done.stdout)["runs"][0]["results"] == [active]
