# Proveedor simulado: no usa credenciales ni llama a AWS. `terraform test`.
mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{}" }
  }
}

variables {
  env                             = "dev"
  aws_region                      = "us-east-1"
  pre_token_generation_lambda_arn = "arn:aws:lambda:us-east-1:123456789012:function:og-dev-pre"
  core_table_name                 = "og-dev-core"
  core_table_arn                  = "arn:aws:dynamodb:us-east-1:123456789012:table/og-dev-core"
  capabilities_table_arn          = "arn:aws:dynamodb:us-east-1:123456789012:table/og-dev-capability-registry"
  specs_bucket_arn                = "arn:aws:s3:::og-dev-specs"
  platform_kms_key_arn            = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"

  provisioning_operator_principals = ["arn:aws:iam::123456789012:role/alta-onboarding"]
}

run "no_role_without_principals" {
  command = plan
  variables {
    provisioning_operator_principals = []
  }
  assert {
    condition     = length(aws_iam_role.provisioning_operator) == 0
    error_message = "Sin principales no hay rol."
  }
}

run "second_factor_required_by_default" {
  command = plan
  assert {
    condition = anytrue([
      for c in data.aws_iam_policy_document.provisioning_operator_trust[0].statement[0].condition :
      c.variable == "aws:MultiFactorAuthPresent" && tolist(c.values) == tolist(["true"])
    ])
    error_message = "La confianza debe exigir segundo factor."
  }
}

run "second_factor_can_be_delegated_to_the_identity_provider" {
  command = plan
  variables {
    provisioning_operator_require_mfa = false
  }
  assert {
    condition     = length(data.aws_iam_policy_document.provisioning_operator_trust[0].statement[0].condition) == 0
    error_message = "Sin la exigencia no hay condicion."
  }
}

run "application_roles_are_rejected" {
  command = plan
  variables {
    provisioning_operator_principals = ["arn:aws:iam::123456789012:role/og-prd-tenant-scoped"]
  }
  expect_failures = [var.provisioning_operator_principals]
}

run "other_accounts_are_rejected" {
  command = plan
  variables {
    provisioning_operator_principals = ["arn:aws:iam::210987654321:role/alta-onboarding"]
  }
  expect_failures = [aws_iam_role.provisioning_operator]
}

run "a_declared_account_is_admitted" {
  command = plan
  variables {
    provisioning_operator_principals       = ["arn:aws:iam::210987654321:role/alta-onboarding"]
    provisioning_operator_trusted_accounts = ["210987654321"]
  }
  assert {
    condition     = length(aws_iam_role.provisioning_operator) == 1
    error_message = "La cuenta declarada se admite."
  }
}
