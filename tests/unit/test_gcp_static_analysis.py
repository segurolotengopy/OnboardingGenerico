"""Controles del Terraform de Google que sostienen las excepciones del análisis estático.

Son pruebas de texto sobre `infra/terraform`: no ejecutan Terraform ni llaman a ninguna nube.
"""

from __future__ import annotations

import re

import pytest
from test_terraform_wiring import _attribute, _block, _env_module, _gcp, _resources


def test_kms_keys_rotate_yearly_by_default() -> None:
    variable = _block(_gcp("kms", "variables.tf"), 'variable "rotation_period"')
    assert _attribute(variable, "default") == '"31536000s"'


def test_each_storage_bucket_declares_its_versioning() -> None:
    main = _gcp("storage")
    buckets = _block(_block(main, "locals"), "buckets =")
    declared = {
        name: _attribute(_block(buckets, f"{name} ="), "versioning")
        for name in re.findall(r"(?m)^    (\w+) = \{", buckets)
    }
    assert declared == {"documents": "true", "biometrics": "true", "staging": "false"}
    shared = _block(main, 'resource "google_storage_bucket" "this"')
    assert _attribute(_block(shared, "versioning"), "enabled") == "each.value.versioning"
    evidence = _block(main, 'resource "google_storage_bucket" "evidence"')
    assert _attribute(_block(evidence, "versioning"), "enabled") == "true"


def test_storage_data_access_is_audited() -> None:
    variables = _gcp("identity", "variables.tf")
    variable = _block(variables, 'variable "data_access_audited_services"')
    default = re.search(r"default\s*=\s*\[(.*?)\]", variable, flags=re.DOTALL)
    assert default is not None
    assert '"storage.googleapis.com"' in default.group(1)
    audit = _block(_gcp("identity"), 'resource "google_project_iam_audit_config" "data_access"')
    assert _attribute(audit, "for_each") == "toset(var.data_access_audited_services)"
    assert re.findall(r'log_type\s*=\s*"(\w+)"', audit).count("DATA_READ") == 1
    assert re.findall(r'log_type\s*=\s*"(\w+)"', audit).count("DATA_WRITE") == 1


def test_no_member_is_exempted_from_the_data_access_audit() -> None:
    for module in ("identity", "observability"):
        audit = _block(_gcp(module), 'resource "google_project_iam_audit_config" "data_access"')
        assert "exempted_members" not in audit, module


@pytest.mark.parametrize("env", ["dev", "stg", "prd"])
def test_no_environment_stops_auditing_storage(env: str) -> None:
    identity = _env_module(env, "gcp_identity")
    if "data_access_audited_services" in identity:
        value = re.search(r"data_access_audited_services\s*=\s*\[(.*?)\]", identity, re.DOTALL)
        assert value and '"storage.googleapis.com"' in value.group(1)


def test_every_kms_key_takes_its_rotation_from_the_variable() -> None:
    keys = _resources(_gcp("kms"), "google_kms_crypto_key")
    assert len(keys) == 2
    assert [_attribute(key, "rotation_period") for key in keys] == ["var.rotation_period"] * 2


@pytest.mark.parametrize("env", ["dev", "stg", "prd"])
def test_no_environment_overrides_the_yearly_rotation(env: str) -> None:
    kms = _env_module(env, "gcp_kms")
    if "rotation_period" in kms:
        assert _attribute(kms, "rotation_period") == '"31536000s"'
