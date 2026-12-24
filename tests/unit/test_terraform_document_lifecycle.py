"""Ciclo de vida de los depósitos: en producción los documentos no vencen por edad.

El plazo legal corre desde el fin de la relación y lo aplica la purga; el ciclo de vida del
depósito cuenta desde la carga y borraría antes de tiempo. Son pruebas de texto sobre
`infra/terraform`: no ejecutan Terraform ni llaman a ninguna nube.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_TERRAFORM = Path(__file__).resolve().parents[2] / "infra" / "terraform"
_CLOUDS = ("aws", "gcp")


def _read(*parts: str) -> str:
    """Contenido sin comentarios de línea: una regla comentada no cuenta."""
    text = _TERRAFORM.joinpath(*parts).read_text(encoding="utf-8")
    return re.sub(r"(?m)^\s*#.*$", "", text)


def _block(text: str, header: str) -> str:
    """Cuerpo del bloque que abre `header {`, emparejando llaves."""
    match = re.search(re.escape(header) + r"\s*\{", text)
    assert match, f"no se encontró el bloque {header}"
    depth = 1
    for position in range(match.end(), len(text)):
        depth += {"{": 1, "}": -1}.get(text[position], 0)
        if depth == 0:
            return text[match.end() : position]
    raise AssertionError(f"bloque sin cerrar: {header}")


def _passed(env: str, cloud: str, name: str) -> str:
    body = _block(_read("envs", env, "main.tf"), f'module "{cloud}_storage"')
    match = re.search(rf"(?m)^\s*{name}\s*=\s*(\S+)", body)
    assert match, f"{env}/{cloud} no pasa {name}"
    return match.group(1)


@pytest.mark.parametrize("cloud", _CLOUDS)
def test_prd_passes_a_literal_null_for_documents(cloud: str) -> None:
    assert _passed("prd", cloud, "document_retention_days") == "null"


@pytest.mark.parametrize("cloud", _CLOUDS)
def test_the_module_default_does_not_expire_documents(cloud: str) -> None:
    body = _block(
        _read("modules", cloud, "storage", "variables.tf"), 'variable "document_retention_days"'
    )
    assert re.search(r"(?m)^\s*default\s*=\s*null\s*$", body)


@pytest.mark.parametrize("name", ["variables.tf", "terraform.tfvars.example", "main.tf"])
def test_prd_cannot_set_the_document_expiry_again(name: str) -> None:
    text = _read("envs", "prd", name)
    assert 'variable "document_retention_days"' not in text
    assert "var.document_retention_days" not in text
    if name == "terraform.tfvars.example":
        assert "document_retention_days" not in text


@pytest.mark.parametrize(
    ("cloud", "attribute"), [("aws", "expiration_days"), ("gcp", "expiration_age")]
)
def test_a_null_value_omits_the_expiry_rule(cloud: str, attribute: str) -> None:
    text = _read("modules", cloud, "storage", "main.tf")
    documents = _block(_block(text, "buckets ="), "documents =")
    assert re.search(rf"{attribute}\s*=\s*var\.document_retention_days\b", documents)
    assert f"for_each = each.value.{attribute} == null ? [] : [each.value.{attribute}]" in text


def test_aws_keeps_the_other_lifecycle_rules() -> None:
    text = _read("modules", "aws", "storage", "main.tf")
    documents = _block(_block(text, "buckets ="), "documents =")
    for storage_class in ("STANDARD_IA", "GLACIER_IR", "DEEP_ARCHIVE"):
        assert f'"{storage_class}"' in documents
    lifecycle = _block(text, 'resource "aws_s3_bucket_lifecycle_configuration" "this"')
    assert "days_after_initiation = 7" in lifecycle
    assert "noncurrent_days = var.noncurrent_version_retention_days" in lifecycle
    assert "expired_object_delete_marker = true" in lifecycle
    assert '"expire-empty-seal-markers"' in lifecycle
    assert 'write_once_buckets = ["documents", "biometrics"]' in text


def test_gcp_keeps_the_other_lifecycle_rules() -> None:
    text = _read("modules", "gcp", "storage", "main.tf")
    documents = _block(_block(text, "buckets ="), "documents =")
    for storage_class in ("NEARLINE", "COLDLINE", "ARCHIVE"):
        assert f'"{storage_class}"' in documents
    bucket = _block(text, 'resource "google_storage_bucket" "this"')
    assert "days_since_noncurrent_time = var.noncurrent_version_retention_days" in bucket
    assert '"AbortIncompleteMultipartUpload"' in bucket


@pytest.mark.parametrize("cloud", _CLOUDS)
@pytest.mark.parametrize(("env", "days"), [("dev", "30"), ("stg", "180")])
def test_dev_and_stg_keep_their_document_expiry(env: str, days: str, cloud: str) -> None:
    assert _passed(env, cloud, "document_retention_days") == days


@pytest.mark.parametrize("cloud", _CLOUDS)
@pytest.mark.parametrize(
    ("env", "value"),
    [("dev", "30"), ("stg", "90"), ("prd", "var.biometric_retention_days")],
)
def test_biometrics_keep_their_expiry(env: str, value: str, cloud: str) -> None:
    assert _passed(env, cloud, "biometric_retention_days") == value


def test_the_biometric_defaults_and_prd_example_stay_at_three_years() -> None:
    for cloud in _CLOUDS:
        body = _block(
            _read("modules", cloud, "storage", "variables.tf"),
            'variable "biometric_retention_days"',
        )
        assert re.search(r"(?m)^\s*default\s*=\s*1095\b", body)
    example = _read("envs", "prd", "terraform.tfvars.example")
    assert re.search(r"(?m)^biometric_retention_days\s*=\s*1095\b", example)
