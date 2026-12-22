"""El Terraform de AWS debe pasar al código lo que éste lee y usar el prefijo que éste escribe.

Son pruebas de texto sobre los archivos de `infra/terraform`: no ejecutan Terraform ni
llaman a AWS. Detectan tres desajustes que ya ocurrieron:

- variables de entorno sin el prefijo ``OG_`` o que ``config.py`` nunca lee;
- políticas de S3 que restringen por ``<tenant>/`` cuando el código escribe ``tenants/<tenant>/``;
- permisos de ``s3:*`` o ``dynamodb:*`` en el rol de ejecución.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_TERRAFORM = _ROOT / "infra" / "terraform"
_COMPUTE = _TERRAFORM / "modules" / "aws" / "compute" / "main.tf"
_CONFIG = _ROOT / "src" / "onboarding_generico" / "config.py"

#: Variables que Terraform pasa y que `config.py` todavía no lee porque las agrega otro
#: trabajo (W5: depósito de biometría separado). Es una lista explícita y cerrada; no
#: relaja la regla general de que toda variable `OG_*` debe existir en `config.py`.
#: Quítela de aquí cuando `config.py` la lea.
_VARIABLES_ADDED_BY_W5 = frozenset({"OG_BIOMETRICS_BUCKET"})


def _common_environment_keys() -> list[str]:
    text = _COMPUTE.read_text(encoding="utf-8")
    marker = "common_environment = merge("
    start = text.index(marker) + len(marker)
    block = text[start : text.index("var.extra_environment", start)]
    return re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", block, flags=re.MULTILINE)


def _config_variables() -> set[str]:
    """Nombres `OG_*` que `load_settings` lee con `_get*(source, "NOMBRE", ...)`."""
    text = _CONFIG.read_text(encoding="utf-8")
    names = re.findall(r'_get(?:_bool|_int|_float)?\(\s*source,\s*"([A-Z_]+)"', text)
    return {f"OG_{name}" for name in names}


def _terraform_files() -> list[Path]:
    files = [*_TERRAFORM.rglob("*.tf"), *_TERRAFORM.rglob("*.json")]
    return sorted(f for f in files if ".terraform" not in f.parts)


def test_the_common_environment_is_not_empty() -> None:
    assert _common_environment_keys(), "no se pudo leer common_environment de compute/main.tf"


def test_every_common_environment_key_starts_with_og() -> None:
    wrong = [key for key in _common_environment_keys() if not key.startswith("OG_")]
    assert wrong == [], f"variables de entorno sin el prefijo OG_: {wrong}"


def test_every_og_variable_terraform_passes_is_read_by_the_code() -> None:
    known = _config_variables() | _VARIABLES_ADDED_BY_W5
    assert "OG_ARTIFACT_BUCKET" in known, "no se pudo leer la lista de variables de config.py"
    unknown = [
        key for key in _common_environment_keys() if key.startswith("OG_") and key not in known
    ]
    assert unknown == [], f"Terraform pasa variables que el código no lee: {unknown}"


def test_the_cloud_provider_and_both_buckets_are_passed() -> None:
    keys = set(_common_environment_keys())
    assert {"OG_CLOUD_PROVIDER", "OG_REGION", "OG_ARTIFACT_BUCKET", "OG_BIOMETRICS_BUCKET"} <= keys


@pytest.mark.parametrize("path", _terraform_files(), ids=lambda p: str(p.relative_to(_TERRAFORM)))
def test_tenant_prefix_policies_always_carry_the_tenants_directory(path: Path) -> None:
    """`PrincipalTag/TenantID}/` seguido de `/` es un prefijo de objeto: debe ir tras `tenants/`."""
    text = path.read_text(encoding="utf-8")
    offenders = [
        match.start()
        for match in re.finditer(r"PrincipalTag/TenantID\}/", text)
        if not text[: match.start()].endswith("tenants/${aws:")
        and not text[: match.start()].endswith("tenants/$${aws:")
    ]
    assert offenders == [], (
        f"{path.relative_to(_ROOT)}: la política usa el tenant como primer segmento del objeto; "
        "el código escribe `tenants/<tenant>/...`"
    )


def test_the_execution_role_has_no_wildcard_service_actions() -> None:
    text = _COMPUTE.read_text(encoding="utf-8")
    assert not re.search(r'"(s3|dynamodb|kms):\*"', text)


def test_the_execution_role_covers_the_object_and_table_operations_the_code_uses() -> None:
    text = _COMPUTE.read_text(encoding="utf-8")
    for action in (
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
        "s3:ListBucket",
        "s3:ListBucketVersions",
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
    ):
        assert f'"{action}"' in text, f"falta {action} en el rol de ejecución"
    assert '"tenants/*"' in text
