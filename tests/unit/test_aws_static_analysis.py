"""Controles de AWS que fija el análisis estático del Terraform (Checkov).

Son pruebas de texto sobre `infra/terraform`: no ejecutan Terraform ni llaman a AWS.
"""

from __future__ import annotations

import re

import pytest
from test_terraform_wiring import _attribute, _aws, _block, _blocks, _env_module, _resources


def test_the_default_security_group_has_no_rules() -> None:
    body = _block(_aws("networking"), 'resource "aws_default_security_group" "this"')
    assert _attribute(body, "vpc_id") == "aws_vpc.this.id"
    assert "ingress" not in body
    assert "egress" not in body


def test_the_rest_api_is_created_before_it_is_destroyed() -> None:
    body = _block(_aws("api"), 'resource "aws_api_gateway_rest_api" "this"')
    assert _attribute(_block(body, "lifecycle"), "create_before_destroy") == "true"


def test_only_the_staging_bucket_is_left_without_versioning() -> None:
    storage = _aws("storage")
    buckets = _block(storage, "buckets =")
    versioning = {
        name: _attribute(_block(buckets, f"{name} ="), "versioning")
        for name in ("documents", "biometrics", "staging", "specs")
    }
    assert versioning == {
        "documents": "true",
        "biometrics": "true",
        "staging": "false",
        "specs": "true",
    }
    assert len(re.findall(r"(?m)^    \w+ = \{", buckets)) == len(versioning)
    evidence = _block(storage, 'resource "aws_s3_bucket_versioning" "evidence"')
    assert _attribute(evidence, "status") == '"Enabled"'
    shared = _block(storage, 'resource "aws_s3_bucket_versioning" "this"')
    assert _attribute(shared, "status") == 'each.value.versioning ? "Enabled" : "Suspended"'
    assert _attribute(shared, "for_each") == "local.buckets"


@pytest.mark.parametrize("name", ["this", "evidence"])
def test_every_bucket_blocks_public_access_and_encrypts_with_kms(name: str) -> None:
    storage = _aws("storage")
    access = _block(storage, f'resource "aws_s3_bucket_public_access_block" "{name}"')
    for setting in (
        "block_public_acls",
        "block_public_policy",
        "ignore_public_acls",
        "restrict_public_buckets",
    ):
        assert _attribute(access, setting) == "true", setting
    encryption = _block(
        storage, f'resource "aws_s3_bucket_server_side_encryption_configuration" "{name}"'
    )
    assert _attribute(encryption, "sse_algorithm") == '"aws:kms"'
    assert _attribute(encryption, "kms_master_key_id") == "var.kms_key_arn"
    versioning = _block(storage, f'resource "aws_s3_bucket_versioning" "{name}"')
    target = "each.value.id" if name == "this" else "aws_s3_bucket.evidence.id"
    assert _attribute(access, "bucket") == target
    assert _attribute(encryption, "bucket") == target
    assert _attribute(versioning, "bucket") == (
        "aws_s3_bucket.this[each.key].id" if name == "this" else target
    )
    if name == "this":
        assert _attribute(access, "for_each") == "aws_s3_bucket.this"
        assert _attribute(encryption, "for_each") == "aws_s3_bucket.this"


def test_the_only_buckets_are_the_shared_set_and_the_evidence_one() -> None:
    names = re.findall(r'resource "aws_s3_bucket" "(\w+)"', _aws("storage"))
    assert sorted(names) == ["evidence", "this"]


def test_the_web_acl_blocks_known_bad_inputs_with_unique_priorities() -> None:
    acl = _block(_aws("api"), 'resource "aws_wafv2_web_acl" "this"')
    rules = [_block(acl[match.start() :], "rule") for match in re.finditer(r"(?m)^  rule \{", acl)]
    priorities = [_attribute(rule, "priority") for rule in rules]
    assert len(priorities) == len(set(priorities))
    (rule,) = [r for r in rules if '"AWSManagedRulesKnownBadInputsRuleSet"' in r]
    assert _attribute(_block(rule, "managed_rule_group_statement"), "vendor_name") == '"AWS"'
    assert _block(rule, "override_action").split() == ["none", "{}"]
    # Una anulación por regla podría dejar el grupo en modo conteo.
    assert "rule_action_override" not in rule
    visibility = _block(rule, "visibility_config")
    assert _attribute(visibility, "sampled_requests_enabled").split()[0] == "false"
    assert _attribute(visibility, "metric_name") == '"KnownBadInputs"'


@pytest.mark.parametrize("env", ["stg", "prd"])
def test_unused_interface_endpoints_stay_off(env: str) -> None:
    networking = _env_module(env, "aws_networking")
    assert _attribute(networking, "enable_interface_endpoints") == "false"
    # Si el cómputo entra en la VPC, los endpoints vuelven a hacer falta.
    assert "vpc_config" not in _env_module(env, "aws_compute")


def test_the_kms_key_policies_name_only_the_expected_principals() -> None:
    root = "[local.root_arn]"

    def configured(name: str) -> str:
        return f"length(var.{name}) > 0 ? var.{name} : {root}"

    expected = {
        "platform_key": [
            root,
            configured("key_administrator_arns"),
            configured("platform_key_user_arns"),
            root,
        ],
        "tenant_key": [root, configured("tenant_key_user_arns")],
    }
    kms = _aws("kms")
    for document, identifiers in expected.items():
        body = _block(kms, f'data "aws_iam_policy_document" "{document}"')
        principals = _blocks(body, "principals")
        assert len(principals) == len(_blocks(body, "statement")), document
        assert [_attribute(p, "identifiers") for p in principals] == identifiers, document
        assert {_attribute(p, "type") for p in principals} == {'"AWS"'}, document
    policies = [_attribute(key, "policy") for key in _resources(kms, "aws_kms_key")]
    assert policies == [
        "data.aws_iam_policy_document.platform_key.json",
        "data.aws_iam_policy_document.tenant_key[each.key].json",
    ]


@pytest.mark.parametrize("env", ["stg", "prd"])
def test_the_web_acl_stays_enabled(env: str) -> None:
    assert _attribute(_env_module(env, "aws_api"), "enable_waf") == "true"


@pytest.mark.parametrize("env", ["dev", "stg", "prd"])
def test_the_access_log_is_kept_for_ninety_days_at_most(env: str) -> None:
    # El registro guarda la IP de origen. Cero significaría conservarlo sin plazo.
    days = int(_attribute(_env_module(env, "aws_api"), "log_retention_days"))
    assert 0 < days <= 90
    if env == "prd":
        assert days == 90
