"""Controles de AWS que fija el análisis estático del Terraform (Checkov).

Son pruebas de texto sobre `infra/terraform`: no ejecutan Terraform ni llaman a AWS.
"""

from __future__ import annotations

from test_terraform_wiring import _attribute, _aws, _block


def test_the_default_security_group_has_no_rules() -> None:
    body = _block(_aws("networking"), 'resource "aws_default_security_group" "this"')
    assert _attribute(body, "vpc_id") == "aws_vpc.this.id"
    assert "ingress" not in body
    assert "egress" not in body


def test_the_rest_api_is_created_before_it_is_destroyed() -> None:
    body = _block(_aws("api"), 'resource "aws_api_gateway_rest_api" "this"')
    assert _attribute(_block(body, "lifecycle"), "create_before_destroy") == "true"
