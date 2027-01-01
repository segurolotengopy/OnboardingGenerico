"""Controles de AWS que fija el análisis estático del Terraform (Checkov).

Son pruebas de texto sobre `infra/terraform`: no ejecutan Terraform ni llaman a AWS.
"""

from __future__ import annotations

import re

import pytest
from test_terraform_wiring import _attribute, _aws, _block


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
    if name == "this":
        assert _attribute(access, "for_each") == "aws_s3_bucket.this"
        assert _attribute(encryption, "for_each") == "aws_s3_bucket.this"


def test_the_only_buckets_are_the_shared_set_and_the_evidence_one() -> None:
    names = re.findall(r'resource "aws_s3_bucket" "(\w+)"', _aws("storage"))
    assert sorted(names) == ["evidence", "this"]
