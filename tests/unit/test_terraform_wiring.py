"""El Terraform de AWS y de Google debe pasar al código lo que éste lee y usar sus nombres.

Son pruebas de texto sobre los archivos de `infra/terraform`: no ejecutan Terraform ni
llaman a ninguna nube. En AWS detectan tres desajustes que ya ocurrieron:

- variables de entorno sin el prefijo ``OG_`` o que ``config.py`` nunca lee;
- políticas de S3 que restringen por ``<tenant>/`` cuando el código escribe ``tenants/<tenant>/``;
- permisos de ``s3:*`` o ``dynamodb:*`` en el rol de ejecución.

En Google comprueban además índices, exención, TTL, borrado suave, PITR, nombres de clave,
tópico y flujo, orquestador apagado y quién puede invocar Cloud Run.
"""

from __future__ import annotations

import ast
import io
import json
import logging
import re
from pathlib import Path

import pytest

from onboarding_generico import observability
from onboarding_generico.domain.tenancy import DEDICATED_TIERS

_ROOT = Path(__file__).resolve().parents[2]
_TERRAFORM = _ROOT / "infra" / "terraform"
_COMPUTE = _TERRAFORM / "modules" / "aws" / "compute" / "main.tf"
_CONFIG = _ROOT / "src" / "onboarding_generico" / "config.py"

#: Variables que Terraform pasa y que `config.py` todavía no lee. Lista explícita y cerrada.
_VARIABLES_PENDING_IN_CONFIG: frozenset[str] = frozenset()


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
    known = _config_variables() | _VARIABLES_PENDING_IN_CONFIG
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


# ---------------------------------------------------------------------------
# Google Cloud
# ---------------------------------------------------------------------------

_GCP = _TERRAFORM / "modules" / "gcp"
_GCP_ADAPTERS = _ROOT / "src" / "onboarding_generico" / "adapters" / "gcp"
_ENVS = ("dev", "stg", "prd")


def _read(path: Path) -> str:
    """Contenido sin comentarios de línea: un recurso comentado no cuenta."""
    return re.sub(r"(?m)^\s*#.*$", "", path.read_text(encoding="utf-8"))


def _gcp(module: str, name: str = "main.tf") -> str:
    return _read(_GCP / module / name)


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


def _resources(text: str, kind: str) -> list[str]:
    names = re.findall(rf'resource "{kind}" "(\w+)"', text)
    return [_block(text, f'resource "{kind}" "{name}"') for name in names]


def _attribute(body: str, name: str) -> str:
    match = re.search(rf"(?m)^\s*{name}\s*=\s*(.+?)\s*$", body)
    assert match, f"falta el atributo {name}"
    return match.group(1)


def _env_module(env: str, module: str) -> str:
    return _block(_read(_TERRAFORM / "envs" / env / "main.tf"), f'module "{module}"')


def _gcp_environment_keys() -> list[str]:
    block = _block(_gcp("compute"), "common_env = merge(\n    ")
    return re.findall(r"(?m)^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", block)


def test_gcp_passes_exactly_the_environment_the_code_needs() -> None:
    keys = _gcp_environment_keys()
    assert sorted(keys) == sorted(
        f"OG_{name}"
        for name in (
            "ENVIRONMENT",
            "CLOUD_PROVIDER",
            "GCP_PROJECT",
            "REGION",
            "LOG_LEVEL",
            "SERVICE_NAME",
            "ARTIFACT_BUCKET",
            "BIOMETRICS_BUCKET",
            "KMS_KEY_ALIAS",
            "FIRESTORE_DATABASE",
            "FIRESTORE_PLATFORM_DATABASE",
            "SIGNER_SERVICE_ACCOUNT",
            "OIDC_ISSUER",
            "OIDC_JWKS_URI",
            "OIDC_AUDIENCE",
            "DOCUMENTAI_PROCESSOR_ID",
            "DOCUMENTAI_LOCATION",
            "VERTEX_MODEL_ID",
            "VERTEX_LOCATION",
            "TENANT_IDS",
            "DEDICATED_KEY_TENANTS",
        )
    )
    unknown = set(keys) - _config_variables() - _VARIABLES_PENDING_IN_CONFIG
    assert unknown == set(), f"Terraform pasa variables que el código no lee: {unknown}"


def test_gcp_compute_receives_the_identity_values_of_the_gateway() -> None:
    compute = _gcp("compute")
    assert _attribute(compute, "OG_TENANT_IDS") == 'join(",", sort(var.tenant_ids))'
    for env in _ENVS:
        body, gateway = _env_module(env, "gcp_compute"), _env_module(env, "gcp_api")
        for passed, validated in (
            ("oidc_issuer", "jwt_issuer"),
            ("oidc_jwks_uri", "jwt_jwks_uri"),
            ("oidc_audience", "jwt_audience"),
        ):
            assert _attribute(body, passed) == _attribute(gateway, validated), (env, passed)
        assert _attribute(body, "tenant_ids") == "keys(var.tenants)", env
        assert _attribute(body, "documentai_processor_id") == "var.gcp_documentai_processor_id"
        assert _attribute(body, "documentai_location") == "var.gcp_documentai_location"
        assert _attribute(body, "vertex_model_id") == "var.gcp_vertex_model_id"
        assert _attribute(body, "vertex_location") == "var.gcp_vertex_location"
    compute = _gcp("compute")
    assert _attribute(compute, "OG_VERTEX_MODEL_ID") == "var.vertex_model_id"
    assert _attribute(compute, "OG_VERTEX_LOCATION") == "var.vertex_location"
    location = _block(_gcp("compute", "variables.tf"), 'variable "vertex_location"')
    assert _attribute(location, "default") == '"us"'


def test_gcp_the_document_service_cannot_be_deployed_without_a_model() -> None:
    main = _gcp("compute")
    service = _block(main, 'resource "google_cloud_run_v2_service" "this"')
    precondition = _block(_block(service, "lifecycle"), "precondition")
    assert _attribute(precondition, "condition") == (
        'each.key != var.gateway_service_key || trimspace(var.vertex_model_id) != ""'
    )
    # Los jobs de purga y vencimiento no dependen del modelo.
    assert "precondition" not in _block(main, 'resource "google_cloud_run_v2_job" "this"')


def test_gcp_compute_receives_the_dedicated_tenants_as_aws_does() -> None:
    compute = _gcp("compute")
    assert _attribute(compute, "OG_DEDICATED_KEY_TENANTS") == (
        'join(",", sort(var.dedicated_tenant_ids))'
    )
    plans = sorted(f'"{tier}"' for tier in DEDICATED_TIERS)
    for kms in (_gcp("kms"), _aws("kms")):
        found = re.search(r"contains\(\[([^\]]*)\], lower\(v\.tier\)\)", kms)
        assert found and sorted(found.group(1).split(", ")) == plans
    output = _block(_gcp("kms", "outputs.tf"), 'output "dedicated_tenant_ids"')
    assert _attribute(output, "value") == "sort(keys(local.dedicated_tenants))"
    for env in _ENVS:
        body = _env_module(env, "gcp_compute")
        assert _attribute(body, "dedicated_tenant_ids") == "module.gcp_kms[0].dedicated_tenant_ids"


def test_gcp_service_and_purge_job_have_no_variable_outside_the_common_environment() -> None:
    compute, gdpr = _gcp("compute"), _gcp("gdpr")
    for text in (compute, gdpr):
        literal = re.findall(r'\bname\s*=\s*"([A-Z][A-Z0-9_]*)"', text)
        assert [name for name in literal if not name.startswith("OG_")] == []
        assert not re.search(r'(?<!dynamic )(?<!")\benv\s*\{', text), "bloque env estático"
    assert compute.count("merge(local.common_env, each.value.environment)") == 2
    assert "for_each = var.environment" in gdpr
    for env in _ENVS:
        body = _env_module(env, "gcp_gdpr")
        assert _attribute(body, "environment") == "module.gcp_compute[0].common_environment"


def test_gcp_prefix_condition_matches_the_keys_the_code_writes() -> None:
    assert 'f"tenants/{tenant_id.value}/"' in _read(_GCP_ADAPTERS / "persistence.py")
    prefixes = [
        match
        for path in sorted(_GCP.rglob("*.tf"))
        for match in re.findall(r"/objects/([^']*)'", _read(path))
    ]
    assert prefixes == ["tenants/${each.value.tenant}/"]


def test_gcp_firestore_indexes_match_the_queries() -> None:
    indexes = {
        (
            _attribute(body, "collection"),
            _attribute(body, "query_scope"),
            tuple(re.findall(r'field_path = "(\w+)"\s+order\s+= "(\w+)"', body)),
        )
        for body in _resources(_gcp("data"), "google_firestore_index")
    }
    assert indexes == {
        (
            '"sessions"',
            '"COLLECTION"',
            (("state", "ASCENDING"), ("created_at", "ASCENDING")),
        ),
        (
            '"audit"',
            '"COLLECTION"',
            (("session_id", "ASCENDING"), ("sequence", "ASCENDING")),
        ),
        (
            '"reviews"',
            '"COLLECTION"',
            (("state", "ASCENDING"), ("priority", "DESCENDING"), ("created_at", "ASCENDING")),
        ),
    }


def test_gcp_session_aggregate_is_not_indexed_and_only_idempotency_expires() -> None:
    fields = {
        (_attribute(body, "collection"), _attribute(body, "field")): body
        for body in _resources(_gcp("data"), "google_firestore_field")
    }
    assert set(fields) == {('"sessions"', '"aggregate"'), ('"idempotency"', '"expires_at"')}
    aggregate = fields['"sessions"', '"aggregate"']
    assert "index_config {}" in aggregate and "ttl_config" not in aggregate
    assert "ttl_config {}" in fields['"idempotency"', '"expires_at"']
    # El TTL exige una marca de tiempo, y es lo que escribe el código.
    assert '{"expires_at": datetime.now(UTC)' in _read(_GCP_ADAPTERS / "persistence.py")


def test_gcp_client_map_documents_are_the_ones_the_code_will_read() -> None:
    """`config.get("google/clients/{sub}/tenant_id")`, con `/` convertido en `:`."""
    document = _block(_gcp("data"), 'resource "google_firestore_document" "client_tenant"')
    assert _attribute(document, "for_each") == "var.client_subjects"
    assert _attribute(document, "database") == "google_firestore_database.platform.name"
    assert _attribute(document, "collection") == '"platform_config"'
    assert _attribute(document, "document_id") == '"google:clients:${each.key}:tenant_id"'
    assert _attribute(document, "fields") == "jsonencode({ value = { stringValue = each.value } })"
    assert "contains(keys(var.tenants), each.value)" in document
    for env in _ENVS:
        body = _env_module(env, "gcp_data")
        assert _attribute(body, "client_subjects") == "var.gcp_client_subjects", env


def test_gcp_buckets_have_soft_delete_disabled() -> None:
    main = _gcp("storage")
    values = [
        _attribute(_block(body, "soft_delete_policy"), "retention_duration_seconds")
        for body in _resources(main, "google_storage_bucket")
    ]
    assert values == ["var.soft_delete_retention_seconds", "0"]
    variable = _block(_gcp("storage", "variables.tf"), 'variable "soft_delete_retention_seconds"')
    assert _attribute(variable, "default") == "0"
    for env in _ENVS:
        assert "soft_delete_retention_seconds" not in _env_module(env, "gcp_storage")


def test_gcp_point_in_time_recovery_is_disabled_everywhere() -> None:
    """Decisión del titular (23/12/2026): lo purgado desaparece de inmediato."""
    variables = _gcp("data", "variables.tf")
    default = _block(variables, 'variable "enable_point_in_time_recovery"')
    assert _attribute(default, "default") == "false"
    for env in _ENVS:
        body = _env_module(env, "gcp_data")
        assert _attribute(body, "enable_point_in_time_recovery") == "false", env


def test_gcp_resource_names_are_the_ones_the_code_builds() -> None:
    field_crypto = _read(_GCP_ADAPTERS / "field_crypto.py")
    assert "ring = self._settings.kms_key_alias" in field_crypto
    assert 'f"{ring}/cryptoKeys/tenant-{tenant_id.value}"' in field_crypto
    tenant_key = _block(_gcp("kms"), 'resource "google_kms_crypto_key" "tenant"')
    assert _attribute(tenant_key, "name") == '"tenant-${each.key}"'
    compute = _gcp("compute")
    assert _attribute(compute, "OG_KMS_KEY_ALIAS") == "var.kms_key_ring_id"
    for env in _ENVS:
        body = _env_module(env, "gcp_compute")
        assert _attribute(body, "kms_key_ring_id") == "module.gcp_kms[0].key_ring_id"

    adapter = _read(_GCP_ADAPTERS / "orchestration.py")
    orchestration = _gcp("orchestration")
    for kind, label, component_pattern in (
        ("google_pubsub_topic", "domain_events", r'topic or settings\.resource_name\("(\w+)"\)'),
        (
            "google_workflows_workflow",
            "onboarding",
            r'workflow_name or settings\.resource_name\("(\w+)"\)',
        ),
    ):
        component = re.search(component_pattern, adapter)
        assert component, component_pattern
        body = _block(orchestration, f'resource "{kind}" "{label}"')
        assert _attribute(body, "name").split(" #")[0] == f'"${{local.name}}-{component.group(1)}"'


def test_gcp_orchestrator_and_triggers_are_off_by_default() -> None:
    orchestration = _gcp("orchestration")
    variables = _gcp("orchestration", "variables.tf")
    assert _attribute(_block(variables, 'variable "enable_saga"'), "default") == "false"
    for header in (
        'resource "google_workflows_workflow" "onboarding"',
        'resource "google_pubsub_subscription" "domain_events"',
        'resource "google_eventarc_trigger" "firestore_case_written"',
    ):
        assert "var.enable_saga" in _attribute(_block(orchestration, header), "count"), header
    alert = _block(
        _gcp("observability"), 'resource "google_monitoring_alert_policy" "workflow_failures"'
    )
    assert _attribute(alert, "count") == "var.enable_saga ? 1 : 0"
    for env in _ENVS:
        saga = _attribute(_env_module(env, "gcp_orchestration"), "enable_saga")
        assert _attribute(_env_module(env, "gcp_observability"), "enable_saga") == saga, env
    gdpr_variables = _gcp("gdpr", "variables.tf")
    for name in ("enable_eventarc_trigger", "enable_retention_sweep"):
        assert _attribute(_block(gdpr_variables, f'variable "{name}"'), "default") == "false"
    for env in _ENVS:
        assert _attribute(_env_module(env, "gcp_orchestration"), "enable_saga") == "false"
        gdpr = _env_module(env, "gcp_gdpr")
        assert _attribute(gdpr, "enable_retention_sweep") == "var.gcp_enable_retention_sweep", env
        assert "enable_eventarc_trigger" not in gdpr


def test_gcp_cloud_run_is_reachable_by_the_gateway_and_never_public() -> None:
    compute = _gcp("compute")
    service = _block(compute, 'resource "google_cloud_run_v2_service" "this"')
    assert '"INGRESS_TRAFFIC_ALL" : each.value.ingress' in service
    invoker = _block(compute, 'resource "google_cloud_run_v2_service_iam_member" "gateway_invoker"')
    assert _attribute(invoker, "role") == '"roles/run.invoker"'
    assert "var.gateway_service_account_email" in _attribute(invoker, "member")
    for env in _ENVS:
        passed = _attribute(_env_module(env, "gcp_compute"), "gateway_service_account_email")
        gateway = _attribute(_env_module(env, "gcp_api"), "gateway_service_account_email")
        assert passed == gateway, env
        assert gateway == "module.gcp_identity[0].gateway_service_account_email", env
    identity = _gcp("identity")
    account = _block(identity, 'resource "google_service_account" "gateway"')
    assert _attribute(account, "account_id") == '"${local.name}-gateway"'
    # Su único permiso se concede sobre el servicio, en gcp/compute.
    assert "google_service_account.gateway.email}" not in identity
    for path in _terraform_files():
        text = _read(path)
        assert not re.search(r'"all(Authenticated)?Users"', text), path


def test_gcp_runtime_and_purge_identities_have_separate_roles() -> None:
    identity = _gcp("identity")
    for role in ("documentai.apiUser", "iam.serviceAccountTokenCreator"):
        assert f'"roles/{role}"' in identity
    assert 'resource "google_service_account" "purge"' in identity
    assert "cloudkms.admin" not in identity
    access = _block(_gcp("data"), 'resource "google_project_iam_member" "runtime_database_access"')
    assert _attribute(access, "role") == '"roles/datastore.user"'
    publisher = _block(
        _gcp("orchestration"), 'resource "google_pubsub_topic_iam_member" "runtime_publisher"'
    )
    assert _attribute(publisher, "role") == '"roles/pubsub.publisher"'
    for env in _ENVS:
        body = _env_module(env, "gcp_gdpr")
        purge = _attribute(body, "purge_service_account_email")
        assert purge == "module.gcp_identity[0].purge_service_account_email", env


def test_gcp_the_api_account_can_only_invoke_the_model_on_vertex() -> None:
    """Un rol predefinido de Vertex permite crear trabajos que leen todos los depósitos."""
    for path in _terraform_files():
        assert not re.search(r"roles/(aiplatform\.|ml\.|editor\b|owner\b)", _read(path)), path
    identity = _gcp("identity")
    role = _block(identity, 'resource "google_project_iam_custom_role" "vertex_predict"')
    assert _expression(role, "permissions") == '["aiplatform.endpoints.predict"]'
    grant = _block(identity, 'resource "google_project_iam_member" "runtime_vertex_predict"')
    assert _attribute(grant, "role") == "google_project_iam_custom_role.vertex_predict.id"
    assert _attribute(grant, "member") == (
        '"serviceAccount:${google_service_account.runtime.email}"'
    )
    predefined = _block(identity, 'resource "google_project_iam_member" "runtime_ai"')
    assert _expression(predefined, "for_each") == 'toset(["roles/documentai.apiUser"])'
    # Ningún otro rol propio agrega permisos de Vertex.
    everything = "".join(_read(path) for path in _terraform_files())
    assert re.findall(r'"(aiplatform\.[A-Za-z]+\.[A-Za-z]+)"', everything) == [
        "aiplatform.endpoints.predict"
    ]


def test_gcp_platform_key_is_granted_to_the_four_service_agents() -> None:
    grant = _block(
        _gcp("kms"), 'resource "google_kms_crypto_key_iam_member" "platform_required_agents"'
    )
    assert _attribute(grant, "role") == '"roles/cloudkms.cryptoKeyEncrypterDecrypter"'
    for agent in (
        "google_storage_project_service_account.gcs",
        "@gcp-sa-firestore.",
        "@gcp-sa-pubsub.",
        "@gcp-sa-artifactregistry.",
    ):
        assert agent in grant, agent


def test_gcp_everything_defaults_to_a_single_region() -> None:
    defaults = [
        (_GCP / "kms" / "variables.tf", "location"),
        (_GCP / "data" / "variables.tf", "location_id"),
        (_GCP / "storage" / "variables.tf", "location"),
    ]
    for env in _ENVS:
        path = _TERRAFORM / "envs" / env / "variables.tf"
        defaults += [
            (path, name)
            for name in ("gcp_region", "gcp_firestore_location", "gcp_storage_location")
        ]
        example = _read(_TERRAFORM / "envs" / env / "terraform.tfvars.example")
        for name in ("gcp_region", "gcp_firestore_location", "gcp_storage_location"):
            assert _attribute(example, name) == '"us-central1"', (env, name)
    for path, name in defaults:
        value = _attribute(_block(_read(path), f'variable "{name}"'), "default")
        assert value == '"us-central1"', (path, name)


def test_gcp_only_the_gateway_service_opens_its_ingress() -> None:
    service = _block(_gcp("compute"), 'resource "google_cloud_run_v2_service" "this"')
    assert _attribute(service, "ingress") == (
        'each.key == var.gateway_service_key ? "INGRESS_TRAFFIC_ALL" : each.value.ingress'
    )
    # Ni un valor por defecto ni un ejemplo pueden abrir los demás servicios.
    examples = [_TERRAFORM / "envs" / env / "terraform.tfvars.example" for env in _ENVS]
    mentions = sum(
        _read(path).count("INGRESS_TRAFFIC_ALL") for path in [*_terraform_files(), *examples]
    )
    assert mentions == 1


def test_gcp_token_creator_is_granted_only_on_the_runtime_itself() -> None:
    everything = "".join(_read(path) for path in sorted(_GCP.rglob("*.tf")))
    assert everything.count("roles/iam.serviceAccountTokenCreator") == 1
    grant = _block(
        _gcp("identity"), 'resource "google_service_account_iam_member" "runtime_self_signer"'
    )
    assert _attribute(grant, "role") == '"roles/iam.serviceAccountTokenCreator"'
    assert _attribute(grant, "service_account_id") == "google_service_account.runtime.name"
    assert _attribute(grant, "member") == (
        '"serviceAccount:${google_service_account.runtime.email}"'
    )


@pytest.mark.parametrize(
    ("module", "resource", "database"),
    [
        ("data", "runtime_database_access", "${google_firestore_database.shared.name}"),
        ("data", "tenant_database_access", "${local.name}-t-${each.key}"),
        ("gdpr", "purge_firestore", "${var.firestore_database_name}"),
        ("data", "runtime_platform_access", "${google_firestore_database.platform.name}"),
        ("data", "provisioning_operator", "${google_firestore_database.platform.name}"),
        ("gdpr", "purge_platform_access", "${var.firestore_platform_database_name}"),
    ],
)
def test_gcp_database_conditions_match_exactly_one_database(
    module: str, resource: str, database: str
) -> None:
    """Con un prefijo sin límite, el inquilino `acme` alcanzaría la base de `acme-2`."""
    grant = _block(_gcp(module), f'resource "google_project_iam_member" "{resource}"')
    assert _attribute(_block(grant, "condition"), "expression") == (
        f"\"resource.name == 'projects/${{var.project_id}}/databases/{database}'\""
    )


#: Todos los roles de Firestore que concede el Terraform, con su miembro. Cerrado a propósito.
_FIRESTORE_GRANTS = {
    ("data", "runtime_database_access"): (
        "datastore.user",
        '"serviceAccount:${var.runtime_service_account_email}"',
    ),
    ("data", "runtime_platform_access"): (
        "datastore.viewer",
        '"serviceAccount:${var.runtime_service_account_email}"',
    ),
    ("data", "provisioning_operator"): ("datastore.user", "each.value"),
    ("data", "tenant_database_access"): (
        "datastore.user",
        '"serviceAccount:${var.tenant_service_account_emails[each.key]}"',
    ),
    ("gdpr", "purge_firestore"): (
        "datastore.user",
        '"serviceAccount:${var.purge_service_account_email}"',
    ),
    ("gdpr", "purge_platform_access"): (
        "datastore.viewer",
        '"serviceAccount:${var.purge_service_account_email}"',
    ),
}


def test_gcp_no_firestore_role_escapes_its_database() -> None:
    """Un rol de Firestore sin condición alcanza todas las bases: la de plataforma dejaría de
    estar protegida. Se exige la lista exacta de concesiones y que ninguna quede fuera de ella."""
    broad = r'"roles/(?:owner|editor|datastore\.\w+|firebase[\w.]*)"'
    mentions = sum(len(re.findall(broad, _read(path))) for path in _terraform_files())
    assert mentions == len(_FIRESTORE_GRANTS)
    for (module, name), (role, member) in _FIRESTORE_GRANTS.items():
        grant = _block(_gcp(module), f'resource "google_project_iam_member" "{name}"')
        assert _attribute(grant, "role") == f'"roles/{role}"', name
        assert _attribute(grant, "member") == member, name
        expression = _attribute(_block(grant, "condition"), "expression")
        assert re.fullmatch(
            r"\"resource\.name == 'projects/\$\{var\.project_id\}/databases/[^']+'\"", expression
        ), name


def test_gcp_only_the_operator_can_write_the_platform_database() -> None:
    writers = set()
    for (module, name), (role, _) in _FIRESTORE_GRANTS.items():
        grant = _block(_gcp(module), f'resource "google_project_iam_member" "{name}"')
        expression = _attribute(_block(grant, "condition"), "expression")
        if "platform" in expression and role != "datastore.viewer":
            writers.add(name)
    assert writers == {"provisioning_operator"}
    data = _gcp("data")
    operator = _block(data, 'resource "google_project_iam_member" "provisioning_operator"')
    assert _attribute(operator, "for_each") == "toset(var.provisioning_operator_members)"
    variables = _gcp("data", "variables.tf")
    members = _block(variables, 'variable "provisioning_operator_members"')
    assert _attribute(members, "default") == "[]"
    # Solo personas o grupos: ni la cuenta de la API ni la de la purga caben en la lista.
    assert '!endswith(lower(member), ".gserviceaccount.com")' in members
    for env in _ENVS:
        body = _env_module(env, "gcp_data")
        assert _attribute(body, "provisioning_operator_members") == (
            "var.gcp_provisioning_operator_members"
        ), env
        declared = _read(_TERRAFORM / "envs" / env / "variables.tf")
        variable = _block(declared, 'variable "gcp_provisioning_operator_members"')
        assert _attribute(variable, "default") == "[]", env


@pytest.mark.parametrize(
    ("member", "accepted"),
    [
        ("user:operadora@example.com", True),
        ("group:alta-onboarding@example.com", True),
        ("user:Operadora.O'Neil+alta@Sub.Example.COM", True),
        ("serviceAccount:x@p.iam.gserviceaccount.com", False),
        ("user:og-dev-runtime@p.iam.gserviceaccount.com", False),
        ("user:og-dev-purge@p.iam.GServiceAccount.com", False),
        ("user:og-dev-runtime@p.iam.gserviceaccount.com.", False),
        ("user:a@example.com.", False),
        ("user:a@example.com ", False),
        (" user:a@example.com", False),
        ("user:a@example.com\n", False),
        ("user:a b@example.com", False),
        ("user:a@example", False),
        ("user:a@@example.com", False),
        ("user:.a@example.com", False),
        ("user:@example.com", False),
        ("domain:example.com", False),
        ("User:a@example.com", False),
        ("allUsers", False),
    ],
)
def test_gcp_the_operator_list_only_admits_people_and_groups(member: str, accepted: bool) -> None:
    """Aplica en Python las dos comprobaciones de la validación de Terraform."""
    variable = _block(_gcp("data", "variables.tf"), 'variable "provisioning_operator_members"')
    condition = _block(variable, "validation")
    found = re.search(r'regex\("(.+)", lower\(member\)\)', condition)
    assert found
    # En HCL la barra va doblada; `$` en RE2 es el final del texto (`\Z` en Python).
    pattern = found[1].replace("\\\\", "\\").removesuffix("$") + r"\Z"
    assert '!endswith(lower(member), ".gserviceaccount.com")' in condition
    valid = bool(re.search(pattern, member.lower())) and not member.lower().endswith(
        ".gserviceaccount.com"
    )
    # El prefijo va en minúsculas tal cual: IAM lo distingue.
    assert 'can(regex("^(user|group):", member))' in condition
    valid = valid and bool(re.match(r"(user|group):", member))
    assert valid is accepted


def test_gcp_the_platform_database_is_as_protected_as_the_shared_one() -> None:
    data = _gcp("data")
    shared = _block(data, 'resource "google_firestore_database" "shared"')
    platform = _block(data, 'resource "google_firestore_database" "platform"')
    for name in (
        "location_id",
        "type",
        "concurrency_mode",
        "point_in_time_recovery_enablement",
        "delete_protection_state",
    ):
        assert _attribute(platform, name) == _attribute(shared, name), name
    assert _block(platform, 'dynamic "cmek_config"') == _block(shared, 'dynamic "cmek_config"')
    assert _attribute(platform, "name") == '"${local.name}-platform"'
    assert _attribute(platform, "depends_on") == "[google_firestore_database.shared]"
    for env in _ENVS:
        for module in ("gcp_compute", "gcp_gdpr"):
            body = _env_module(env, module)
            assert _attribute(body, "firestore_platform_database_name") == (
                "module.gcp_data[0].platform_database_name"
            ), (env, module)
            assert _attribute(body, "firestore_database_name") == (
                "module.gcp_data[0].shared_database_name"
            ), (env, module)
    compute = _gcp("compute")
    assert _attribute(compute, "OG_FIRESTORE_PLATFORM_DATABASE") == (
        "var.firestore_platform_database_name"
    )


def test_gcp_purge_key_grants_have_keys_known_at_plan_time() -> None:
    grant = _block(_gcp("gdpr"), 'resource "google_kms_crypto_key_iam_member" "purge_shredding"')
    assert _attribute(grant, "for_each") == "var.tenant_key_ids"
    for env in _ENVS:
        passed = _attribute(_env_module(env, "gcp_gdpr"), "tenant_key_ids")
        assert passed == "module.gcp_kms[0].tenant_key_ids", env


def test_gcp_batch_jobs_run_the_job_entry_point_with_the_api_image() -> None:
    """La imagen de la API arranca el servidor: sin `command` un job no terminaría nunca."""
    job = _block(_gcp("gdpr"), 'resource "google_cloud_run_v2_job" "purge"')
    assert _attribute(job, "command") == '["python"]'
    assert _attribute(job, "args") == (
        '["-m", "onboarding_generico.handlers.gcp.jobs", "retention-sweep"]'
    )
    expire = _block(_gcp("gdpr"), 'resource "google_cloud_run_v2_job" "expire"')
    assert _attribute(expire, "command") == '["python"]'
    assert _attribute(expire, "args") == '["-m", "onboarding_generico.handlers.gcp.jobs", "expire"]'
    assert "for_each = var.environment" in expire
    scheduler = _block(_gcp("gdpr"), 'resource "google_cloud_scheduler_job" "expiry_sweep"')
    assert _attribute(scheduler, "count") == "var.enable_expiry_sweep ? 1 : 0"
    variable = _block(_gcp("gdpr", "variables.tf"), 'variable "enable_expiry_sweep"')
    assert _attribute(variable, "default") == "false"
    for env in _ENVS:
        passed = _attribute(_env_module(env, "gcp_gdpr"), "enable_expiry_sweep")
        assert passed == "var.gcp_enable_expiry_sweep", env
        image = _attribute(_env_module(env, "gcp_gdpr"), "purge_image")
        assert image == "module.gcp_compute[0].gateway_service_image", env


@pytest.mark.parametrize("env", _ENVS)
@pytest.mark.parametrize("name", ["gcp_enable_retention_sweep", "gcp_enable_expiry_sweep"])
def test_gcp_the_sweeps_stay_off_in_every_environment(env: str, name: str) -> None:
    variables = _read(_TERRAFORM / "envs" / env / "variables.tf")
    assert _attribute(_block(variables, f'variable "{name}"'), "default") == "false"


def test_gcp_the_failure_metric_covers_both_batch_jobs() -> None:
    metric = _block(_gcp("gdpr"), 'resource "google_logging_metric" "purge_failures"')
    condition = _attribute(metric, "filter")
    either = (
        r"\(resource\.labels\.job_name=\S+google_cloud_run_v2_job\.purge\.name\S+"
        r" OR resource\.labels\.job_name=\S+google_cloud_run_v2_job\.expire\.name\S+\)"
    )
    assert re.search(either, condition), condition


# ---------------------------------------------------------------------------
# AWS: despliegue sin orquestador
# ---------------------------------------------------------------------------

_AWS = _TERRAFORM / "modules" / "aws"
_SRC = _ROOT / "src" / "onboarding_generico"
_HANDLERS = _SRC / "handlers" / "aws" / "lambda_handlers.py"
_HANDLER_PREFIX = "onboarding_generico.handlers.aws.lambda_handlers."

_COMMON_AWS_VARIABLES = frozenset(
    f"OG_{name}"
    for name in (
        "ENVIRONMENT",
        "CLOUD_PROVIDER",
        "REGION",
        "LOG_LEVEL",
        "SERVICE_NAME",
        "ARTIFACT_BUCKET",
        "BIOMETRICS_BUCKET",
        "STORAGE_KMS_KEY_ARN",
    )
)
#: Lo que cada función recibe además de lo común.
_AWS_FUNCTION_VARIABLES = {
    "authorizer": {"OG_COGNITO_USER_POOL_ID", "OG_COGNITO_ALLOWED_CLIENT_IDS"},
    "api": {
        "OG_SPECS_BUCKET",
        "OG_EVENT_BUS_NAME",
        "OG_DEDICATED_KEY_TENANTS",
        "OG_STATE_MACHINE_ARN",
        "OG_BEDROCK_MODEL_ID",
    },
    "gdpr-purge": {"OG_TENANT_IDS", "OG_DEDICATED_KEY_TENANTS"},
    "expire-sessions": {"OG_TENANT_IDS"},
}


def _aws(module: str, name: str = "main.tf") -> str:
    return _read(_AWS / module / name)


def _handler_variables() -> set[str]:
    """Variables que los manejadores leen directamente del entorno."""
    return set(re.findall(r'os\.environ\.get\("(OG_[A-Z_]+)"', _read(_HANDLERS)))


def _function_environment() -> dict[str, set[str]]:
    block = _block(_aws("compute"), "function_environment =")
    found: dict[str, set[str]] = {}
    matches = list(re.finditer(r'(?m)^\s*"([a-z-]+)" = ', block))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(block)
        found[match.group(1)] = set(re.findall(r"\b(OG_[A-Z_]+)\s*=", block[match.end() : end]))
    return found


def test_aws_each_function_receives_exactly_its_variables() -> None:
    assert set(_common_environment_keys()) == _COMMON_AWS_VARIABLES
    assert _function_environment() == _AWS_FUNCTION_VARIABLES
    passed = _COMMON_AWS_VARIABLES.union(*_AWS_FUNCTION_VARIABLES.values())
    unknown = passed - _config_variables() - _handler_variables()
    assert unknown == set(), f"Terraform pasa variables que el código no lee: {unknown}"
    zip_function = _block(_aws("compute"), 'resource "aws_lambda_function" "zip"')
    assert "local.function_environment[each.key]" in zip_function
    trigger = _block(_aws("compute"), 'resource "aws_lambda_function" "identity_trigger"')
    assert "function_environment" not in trigger


@pytest.mark.parametrize("env", _ENVS)
def test_aws_declared_handlers_exist(env: str) -> None:
    example = _read(_TERRAFORM / "envs" / env / "terraform.tfvars.example")
    functions = _block(example, "aws_zip_functions =")
    declared = dict(re.findall(r'"([a-z-]+)" = \{[^}]*?handler\s*=\s*"([^"]+)"', functions))
    assert set(declared) == {
        "pre-token-generation",
        "authorizer",
        "api",
        "gdpr-purge",
        "expire-sessions",
    }
    defined = set(re.findall(r"(?m)^def (\w+)\(event", _read(_HANDLERS)))
    for name, handler in declared.items():
        assert handler.startswith(_HANDLER_PREFIX), (env, name)
        assert handler.removeprefix(_HANDLER_PREFIX) in defined, (env, name)
    assert re.search(r"(?m)^aws_container_functions = \{\}", example), env


def test_aws_authorizer_context_is_tenant_id() -> None:
    assert '{"tenant_id": identity.tenant_id.value' in _read(_HANDLERS)
    everything = "".join(_read(path) for path in sorted(_AWS.rglob("*.tf")))
    assert set(re.findall(r"\$context\.authorizer\.(\w+)", everything)) == {"tenant_id"}


def test_aws_routes_are_the_ones_of_the_contract() -> None:
    contract = (_ROOT / "api" / "openapi.yaml").read_text(encoding="utf-8")
    paths = set(re.findall(r"(?m)^  (/\S+):$", contract))
    api = _aws("api")
    roots = re.findall(r'"([^"]+)"', _block(api, 'resource "aws_api_gateway_resource" "root"'))
    actions = re.findall(r'"(\w+)"', re.search(r"session_actions = toset\((.*)\)", api)[1])
    declared = {f"/{root}" for root in roots} | {f"/sessions/{{sessionId}}/{a}" for a in actions}
    assert declared == paths
    assert "onboarding" not in _block(api, 'resource "aws_api_gateway_resource" "root"')
    assert "{proxy+}" not in api and 'path_part   = "v1"' not in api
    post = _block(api, 'resource "aws_api_gateway_method" "post"')
    assert _attribute(post, "authorization") == '"CUSTOM"'
    health = _block(api, 'resource "aws_api_gateway_method" "health"')
    assert _attribute(health, "authorization") == '"NONE"'
    assert _attribute(health, "http_method") == '"GET"'
    assert 'root["healthz"]' in _attribute(health, "resource_id")
    # Ningún otro método queda sin autorizador.
    assert api.count('"NONE"') == 1


def test_aws_authorizer_cache_is_disabled() -> None:
    variable = _block(_aws("api", "variables.tf"), 'variable "authorizer_cache_ttl_seconds"')
    assert _attribute(variable, "default") == "0"
    for env in _ENVS:
        value = _attribute(_env_module(env, "aws_api"), "authorizer_cache_ttl_seconds")
        assert value.split()[0] == "0", env


def test_aws_machine_to_machine_identity() -> None:
    identity = _aws("identity")
    client = _block(identity, 'resource "aws_cognito_user_pool_client" "tenant"')
    assert _attribute(client, "for_each") == "local.tenant_clients"
    assert _attribute(client, "allowed_oauth_flows") == '["client_credentials"]'
    assert 'resource "aws_cognito_user_pool_domain"' in identity
    assert 'resource "aws_cognito_resource_server"' in identity
    pool = _block(identity, 'resource "aws_cognito_user_pool" "this"')
    trigger = _block(pool, "pre_token_generation_config")
    assert _attribute(trigger, "lambda_version") == '"V3_0"'
    for env in _ENVS:
        body = _env_module(env, "aws_identity")
        assert _attribute(body, "pre_token_generation_lambda_arn") == (
            'module.aws_compute[0].identity_trigger_function_arns["pre-token-generation"]'
        )
        compute = _env_module(env, "aws_compute")
        assert _attribute(compute, "cognito_allowed_client_ids") == (
            "module.aws_identity[0].all_client_ids"
        )


def test_aws_keystore_has_no_point_in_time_recovery() -> None:
    keystore = _block(_aws("data"), 'resource "aws_dynamodb_table" "keystore"')
    assert _attribute(_block(keystore, "point_in_time_recovery"), "enabled") == "false"


def test_aws_grants_use_the_encryption_context_subset() -> None:
    everything = "".join(_read(path) for path in sorted(_AWS.rglob("*.tf")))
    assert "encryption_context_equals" not in everything
    grant = _block(_aws("kms"), 'resource "aws_kms_grant" "tenant_data_access"')
    assert "encryption_context_subset" in grant


def test_aws_only_dedicated_tenants_get_a_key() -> None:
    kms = _aws("kms")
    tiers = re.search(r"contains\(\[([^\]]*)\], lower\(v\.tier\)\)", kms)
    assert tiers
    # Los niveles dedicados son una regla de dominio: el adaptador de AWS los toma de ahí.
    code = _read(_SRC / "domain" / "tenancy.py")
    expected = re.search(r"DEDICATED_TIERS.*?frozenset\(\{([^}]*)\}\)", code)
    assert expected
    assert "DEDICATED_TIERS" in _read(_SRC / "adapters" / "aws" / "tenant_config.py")
    assert set(re.findall(r'"(\w+)"', tiers[1])) == set(re.findall(r'"(\w+)"', expected[1]))
    for header in (
        'data "aws_iam_policy_document" "tenant_key"',
        'resource "aws_kms_key" "tenant"',
        'resource "aws_kms_alias" "tenant"',
    ):
        assert _attribute(_block(kms, header), "for_each") == "local.dedicated_tenants", header
    grant = _block(kms, 'resource "aws_kms_grant" "tenant_data_access"')
    assert "in local.dedicated_tenants" in _attribute(grant, "for_each")
    alias = _block(kms, 'resource "aws_kms_alias" "tenant"')
    assert _attribute(alias, "name") == '"alias/${local.name}-tenant-${each.key}"'


def _expression(body: str, name: str) -> str:
    """Valor de un atributo, aunque sea una lista en varias líneas, sin espacios."""
    match = re.search(rf"(?m)^\s*{name}\s*=\s*", body)
    assert match, f"falta el atributo {name}"
    depth = 0
    for position in range(match.end(), len(body)):
        depth += {"[": 1, "(": 1, "{": 1, "]": -1, ")": -1, "}": -1}.get(body[position], 0)
        if depth == 0 and body[position] == "\n":
            break
    value = re.sub(r"(?m)\s+#.*$", "", body[match.end() : position])
    return re.sub(r"\s+", "", value).replace(",]", "]")


def _blocks(text: str, header: str) -> list[str]:
    """Todos los bloques `header {` de un texto; `header` es una expresión regular."""
    found = []
    for match in re.finditer(rf"(?m)^\s*({header})\s*\{{", text):
        found.append(_block(text[match.start() :], match.group(1)))
    return found


Statement = tuple[str, str, str, tuple[tuple[str, str, str], ...]]


def _statements(module: str, document: str) -> list[Statement]:
    """`(efecto, acciones, recursos, condiciones)` de cada sentencia de una política."""
    body = _block(_aws(module), f'data "aws_iam_policy_document" "{document}"')
    found = []
    for statement in _blocks(body, "(?:statement|content)"):
        conditions = tuple(
            (
                _expression(c, "test").strip('"'),
                _expression(c, "variable").strip('"'),
                _expression(c, "values"),
            )
            for c in _blocks(statement, "condition")
        )
        actions = ",".join(sorted(re.findall(r'"([^"]+)"', _expression(statement, "actions"))))
        found.append(
            (
                # Sin `effect`, Terraform asume `Allow`.
                _expression(statement, "effect").strip('"') if "effect" in statement else "Allow",
                actions,
                _expression(statement, "resources"),
                conditions,
            )
        )
    return found


def _allow(actions: str, resources: str, *conditions: tuple[str, str, str]) -> Statement:
    return ("Allow", ",".join(sorted(actions.split())), resources, conditions)


_CORE = "[var.core_table_arn]"
_CORE_AND_INDEXES = '[var.core_table_arn,"${var.core_table_arn}/index/*"]'
_KEYSTORE = "[var.keystore_table_arn]"
_PLATFORM_KEY = "[var.platform_kms_key_arn]"
_TENANT_PREFIX = ("StringLike", "s3:prefix", '["tenants/*"]')

_EXPECTED_POLICIES: dict[tuple[str, str], list[Statement]] = {
    ("compute", "base"): [_allow("kms:Decrypt", _PLATFORM_KEY)],
    ("compute", "deny_platform_writes"): [
        (
            "Deny",
            "dynamodb:DeleteItem,dynamodb:PutItem,dynamodb:UpdateItem",
            _CORE,
            (("ForAnyValue:StringLike", "dynamodb:LeadingKeys", '["PLATFORM#*","SPEC#*"]'),),
        )
    ],
    ("compute", "pre_token_generation"): [
        _allow(
            "dynamodb:GetItem",
            _CORE,
            ("ForAllValues:StringEquals", "dynamodb:LeadingKeys", '["PLATFORM#CONFIG"]'),
        )
    ],
    ("compute", "authorizer"): [_allow("dynamodb:GetItem", _CORE)],
    ("compute", "expire_sessions"): [
        _allow(
            "dynamodb:GetItem dynamodb:Query dynamodb:PutItem dynamodb:UpdateItem",
            _CORE_AND_INDEXES,
        )
    ],
    ("compute", "gdpr_purge"): [
        _allow("dynamodb:PutItem dynamodb:DeleteItem", "[var.locks_table_arn]"),
        _allow("kms:GenerateDataKey kms:DescribeKey", _PLATFORM_KEY),
    ],
    ("compute", "api"): [
        _allow(
            "dynamodb:GetItem dynamodb:PutItem dynamodb:UpdateItem dynamodb:DeleteItem "
            "dynamodb:Query",
            _CORE_AND_INDEXES,
        ),
        _allow("dynamodb:Query", "[var.capabilities_table_arn]"),
        _allow(
            "dynamodb:GetItem dynamodb:Query dynamodb:PutItem dynamodb:ConditionCheckItem",
            _KEYSTORE,
        ),
        _allow("kms:GenerateDataKey kms:DescribeKey", _PLATFORM_KEY),
        _allow(
            "kms:Decrypt kms:GenerateDataKey",
            "[statement.value]",
            ("StringEquals", "kms:EncryptionContext:tenant", "[statement.key]"),
        ),
        _allow("kms:DescribeKey", "values(var.dedicated_tenant_key_arns)"),
        _allow(
            "s3:GetObject s3:GetObjectVersion s3:PutObject s3:DeleteObjectVersion",
            "local.tenant_object_arns",
        ),
        _allow(
            "s3:ListBucket s3:ListBucketVersions",
            "[var.documents_bucket_arn,var.biometrics_bucket_arn]",
            _TENANT_PREFIX,
        ),
        (
            "Deny",
            "s3:PutObject",
            '["${var.documents_bucket_arn}/*","${var.biometrics_bucket_arn}/*"]',
            (
                (
                    "StringNotEquals",
                    "s3:x-amz-server-side-encryption-aws-kms-key-id",
                    "[var.platform_kms_key_arn]",
                ),
            ),
        ),
        _allow("s3:GetObject", '["${var.specs_bucket_arn}/*"]'),
        _allow("s3:ListBucket", "[var.specs_bucket_arn]"),
        _allow("events:PutEvents", "[var.event_bus_arn]"),
        _allow(
            "textract:DetectDocumentText rekognition:CompareFaces "
            "rekognition:CreateFaceLivenessSession rekognition:GetFaceLivenessSessionResults",
            '["*"]',
        ),
        _allow("bedrock:InvokeModel", "[local.bedrock_source_model_arn]"),
        _allow("bedrock:InvokeModel", "[local.bedrock_profile_arn]"),
        _allow(
            "bedrock:InvokeModel",
            "local.bedrock_profile_model_arns",
            ("StringEquals", "bedrock:InferenceProfileArn", "[local.bedrock_profile_arn]"),
        ),
    ],
    ("identity", "provisioning_operator"): [
        _allow("dynamodb:GetItem dynamodb:Query", _CORE),
        _allow(
            "dynamodb:PutItem",
            _CORE,
            (
                "ForAllValues:StringLike",
                "dynamodb:LeadingKeys",
                '["PLATFORM#TENANTS","PLATFORM#PROVISIONING","SPEC#*"]',
            ),
        ),
        _allow(
            "dynamodb:PutItem",
            _CORE,
            ("ForAllValues:StringLike", "dynamodb:LeadingKeys", '["TENANT#*"]'),
            (
                "ForAllValues:StringEquals",
                "dynamodb:Attributes",
                '["PK","SK","tenant_id","config","principal","actions",'
                '"primary_provider","fallbacks"]',
            ),
            ("StringEqualsIfExists", "dynamodb:ReturnValues", '["NONE"]'),
        ),
        _allow(
            "dynamodb:Query dynamodb:PutItem dynamodb:UpdateItem", "[var.capabilities_table_arn]"
        ),
        _allow("s3:ListBucket", "[var.specs_bucket_arn]"),
        _allow("s3:GetObject s3:PutObject", '["${var.specs_bucket_arn}/*"]'),
        _allow(
            "kms:Decrypt kms:GenerateDataKey kms:DescribeKey",
            _PLATFORM_KEY,
            (
                "StringEquals",
                "kms:ViaService",
                '["dynamodb.${var.aws_region}.amazonaws.com","s3.${var.aws_region}.amazonaws.com"]',
            ),
        ),
    ],
    ("gdpr", "purge"): [
        _allow(
            "dynamodb:DescribeStream dynamodb:GetRecords dynamodb:GetShardIterator "
            "dynamodb:ListStreams",
            "[var.core_table_stream_arn]",
        ),
        _allow(
            "dynamodb:GetItem dynamodb:Query dynamodb:PutItem dynamodb:UpdateItem "
            "dynamodb:DeleteItem",
            _CORE_AND_INDEXES,
        ),
        _allow("dynamodb:GetItem dynamodb:Query dynamodb:PutItem dynamodb:DeleteItem", _KEYSTORE),
        _allow(
            "s3:DeleteObjectVersion",
            '[forarninvar.erasable_bucket_arns:"${arn}/tenants/*"]',
        ),
        _allow("s3:PutObject", '[forarninvar.erasable_bucket_arns:"${arn}/tenants/*"]'),
        _allow("s3:ListBucketVersions", "var.erasable_bucket_arns", _TENANT_PREFIX),
        _allow("kms:ScheduleKeyDeletion kms:DescribeKey", "var.tenant_kms_key_arns"),
        _allow("sqs:SendMessage", "[aws_sqs_queue.purge_dlq.arn]"),
    ],
}


@pytest.mark.parametrize(("module", "document"), sorted(_EXPECTED_POLICIES))
def test_aws_each_policy_grants_exactly_what_the_code_calls(module: str, document: str) -> None:
    assert _statements(module, document) == _EXPECTED_POLICIES[(module, document)]


def test_aws_no_policy_escapes_the_comparison() -> None:
    for module in ("compute", "gdpr"):
        declared = set(re.findall(r'data "aws_iam_policy_document" "(\w+)"', _aws(module)))
        compared = {document for owner, document in _EXPECTED_POLICIES if owner == module}
        assert declared - {"lambda_assume", "dlq"} == compared, module
    assert _expression(_aws("compute"), "tenant_object_arns") == (
        '["${var.documents_bucket_arn}/tenants/*","${var.biometrics_bucket_arn}/tenants/*"]'
    )


def test_aws_the_provisioning_operator_role_only_exists_with_principals() -> None:
    identity = _aws("identity")
    assert _attribute(identity, "provisioning_operator_enabled") == (
        "length(var.provisioning_operator_principals) > 0"
    )
    for kind, name in (
        ('resource "aws_iam_role"', "provisioning_operator"),
        ('resource "aws_iam_role_policy"', "provisioning_operator"),
        ('data "aws_iam_policy_document"', "provisioning_operator_trust"),
    ):
        body = _block(identity, f'{kind} "{name}"')
        assert _attribute(body, "count") == "local.provisioning_operator_enabled ? 1 : 0", name
    role = _block(identity, 'resource "aws_iam_role" "provisioning_operator"')
    assert _attribute(role, "name") == '"${local.name}-provisioning-operator"'
    trust = _block(identity, 'data "aws_iam_policy_document" "provisioning_operator_trust"')
    assert _expression(trust, "actions") == '["sts:AssumeRole"]'
    principals = _block(trust, "principals")
    assert _attribute(principals, "type") == '"AWS"'
    assert _attribute(principals, "identifiers") == "var.provisioning_operator_principals"
    variable = _block(
        _aws("identity", "variables.tf"), 'variable "provisioning_operator_principals"'
    )
    assert _attribute(variable, "default") == "[]"
    # Ninguna función ni otro módulo recibe este rol.
    for path in _terraform_files():
        if "modules/aws/identity" not in path.as_posix():
            assert "aws_iam_role.provisioning_operator" not in _read(path), path


def test_aws_the_operator_tenant_writes_are_limited_to_control_item_attributes() -> None:
    """Sin la condición de atributos se podría escribir una sesión `APPROVED`."""
    from onboarding_generico.adapters.aws.persistence import binding_item
    from onboarding_generico.adapters.aws.tenant_config import grant_item, tenant_config_item
    from onboarding_generico.domain.enums import Capability
    from onboarding_generico.domain.value_objects import TenantId

    tenant = TenantId("acme")
    written = {
        *tenant_config_item(tenant, {}),
        *grant_item("principal", tenant, []),
        *binding_item(tenant, next(iter(Capability)), "proveedor", []),
    }
    statements = _statements("identity", "provisioning_operator")
    tenant_writes = [
        {variable: values for _, variable, values in conditions}
        for _, actions, _, conditions in statements
        if "dynamodb:PutItem" in actions and any("TENANT#" in values for _, _, values in conditions)
    ]
    assert len(tenant_writes) == 1
    assert set(re.findall(r'"([^"]+)"', tenant_writes[0]["dynamodb:Attributes"])) == written


def test_aws_the_operator_role_checks_the_account_and_the_second_factor() -> None:
    identity = _aws("identity")
    role = _block(identity, 'resource "aws_iam_role" "provisioning_operator"')
    condition = _expression(_block(role, "precondition"), "condition")
    assert "concat([local.account_id],var.provisioning_operator_trusted_accounts)" in condition
    trust = _block(identity, 'data "aws_iam_policy_document" "provisioning_operator_trust"')
    factor = _block(trust, 'dynamic "condition"')
    assert _attribute(factor, "for_each") == "var.provisioning_operator_require_mfa ? [1] : []"
    content = _block(factor, "content")
    assert _attribute(content, "variable") == '"aws:MultiFactorAuthPresent"'
    assert _expression(content, "values") == '["true"]'
    variables = _aws("identity", "variables.tf")
    assert (
        _attribute(_block(variables, 'variable "provisioning_operator_require_mfa"'), "default")
        == "true"
    )
    assert (
        _attribute(
            _block(variables, 'variable "provisioning_operator_trusted_accounts"'), "default"
        )
        == "[]"
    )


def test_aws_the_provisioning_operator_cannot_delete_scan_or_use_wildcards() -> None:
    statements = _statements("identity", "provisioning_operator")
    actions = {action for _, joined, _, _ in statements for action in joined.split(",")}
    assert all("*" not in action for action in actions)
    assert not actions & {
        "dynamodb:DeleteItem",
        "dynamodb:Scan",
        "dynamodb:BatchWriteItem",
        "s3:DeleteObject",
        "s3:DeleteObjectVersion",
    }
    # El mapa cliente -> inquilino lo escribe Terraform, no el operador.
    writes = [c for _, joined, _, c in statements if "dynamodb:PutItem" in joined and c]
    assert writes and all("PLATFORM#CONFIG" not in values for c in writes for _, _, values in c)


@pytest.mark.parametrize(
    ("principal", "accepted"),
    [
        ("arn:aws:iam::123456789012:user/operadora", True),
        ("arn:aws:iam::123456789012:role/alta-onboarding", True),
        (
            "arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/"
            "AWSReservedSSO_Alta_0123456789abcdef",
            True,
        ),
        ("*", False),
        ("123456789012", False),
        ("arn:aws:iam::123456789012:root", False),
        ("arn:aws:iam::*:role/alta", False),
        ("arn:aws:iam::123456789012:role/*", False),
        ("arn:aws:iam::123456789012:role/og-dev-api-execution", False),
        ("arn:aws:iam::123456789012:role/x/og-prd-gdpr-purge-execution", False),
        ("arn:aws:iam::123456789012:role/OG-Dev-API-Execution", False),
        ("arn:aws:iam::123456789012:role/og-prd-tenant-scoped", False),
        ("arn:aws:iam::123456789012:role/og-prd-platform", False),
        ("arn:aws:iam::123456789012:role/og-prd-sfn-parent", False),
        ("arn:aws:iam::123456789012:role/x/og-prd-gdpr-scheduler", False),
        ("arn:aws:iam::123456789012:user/og-operadora", True),
        ("arn:aws:sts::123456789012:assumed-role/alta/sesion", False),
        ("lambda.amazonaws.com", False),
        ("arn:aws:iam::123456789012:user/a\n", False),
    ],
)
def test_aws_the_operator_list_only_admits_named_users_and_roles(
    principal: str, accepted: bool
) -> None:
    """Aplica en Python las dos comprobaciones de la validación de Terraform."""
    variables = _aws("identity", "variables.tf")
    condition = _block(
        _block(variables, 'variable "provisioning_operator_principals"'), "validation"
    )
    allowed, application = re.findall(r'regex\("(.+?)",', condition)
    # En RE2 `$` es el final del texto (`\Z` en Python).
    allowed, application = (p.removesuffix("$") + r"\Z" for p in (allowed, application))
    valid = bool(re.search(allowed, principal)) and not re.search(application, principal.lower())
    assert valid is accepted


@pytest.mark.parametrize("env", _ENVS)
def test_aws_the_provisioning_operator_is_wired_the_same_everywhere(env: str) -> None:
    body = _env_module(env, "aws_identity")
    expected = {
        "provisioning_operator_principals": "var.aws_provisioning_operator_principals",
        "provisioning_operator_trusted_accounts": (
            "var.aws_provisioning_operator_trusted_accounts"
        ),
        "provisioning_operator_require_mfa": "var.aws_provisioning_operator_require_mfa",
        "core_table_arn": "module.aws_data[0].core_table_arn",
        "capabilities_table_arn": "module.aws_data[0].capabilities_table_arn",
        "specs_bucket_arn": "module.aws_storage[0].specs_bucket_arn",
        "platform_kms_key_arn": "module.aws_kms[0].platform_key_arn",
    }
    for name, value in expected.items():
        assert _attribute(body, name) == value, name
    declared = _read(_TERRAFORM / "envs" / env / "variables.tf")
    variable = _block(declared, 'variable "aws_provisioning_operator_principals"')
    assert _attribute(variable, "default") == "[]"


def test_aws_no_function_can_write_platform_partitions() -> None:
    compute = _aws("compute")
    base = _block(compute, 'data "aws_iam_policy_document" "base"')
    assert _expression(base, "source_policy_documents") == (
        "[data.aws_iam_policy_document.deny_platform_writes.json]"
    )
    # Toda política de función hereda de `base`, y también las funciones sin política propia.
    for name in ("pre_token_generation", "authorizer", "api", "expire_sessions", "gdpr_purge"):
        document = _block(compute, f'data "aws_iam_policy_document" "{name}"')
        assert _expression(document, "source_policy_documents") == (
            "[data.aws_iam_policy_document.base.json]"
        ), name
    assert "data.aws_iam_policy_document.base.json)" in compute


def test_aws_every_invocation_permission_names_its_source() -> None:
    permissions = [
        body
        for path in sorted(_AWS.rglob("main.tf"))
        for body in _resources(_read(path), "aws_lambda_permission")
    ]
    assert sorted(_attribute(body, "source_arn") for body in permissions) == [
        '"${aws_api_gateway_rest_api.this.execution_arn}/*/*"',
        "aws_cloudwatch_event_rule.expiry_sweep[each.key].arn",
        "aws_cognito_user_pool.this.arn",
    ]


def test_aws_each_function_has_its_own_role_and_policy() -> None:
    compute = _aws("compute")
    policies = _block(compute, "function_policies =")
    assert dict(re.findall(r'"([a-z-]+)"\s+= data\.aws_iam_policy_document\.(\w+)', policies)) == {
        "pre-token-generation": "pre_token_generation",
        "authorizer": "authorizer",
        "api": "api",
        "gdpr-purge": "gdpr_purge",
        "expire-sessions": "expire_sessions",
    }
    role = _block(compute, 'resource "aws_iam_role" "execution"')
    assert _attribute(role, "for_each") == "local.function_keys"
    for env in _ENVS:
        passed = _attribute(_env_module(env, "aws_gdpr"), "purge_function_role_name")
        assert passed == 'module.aws_compute[0].execution_role_names["gdpr-purge"]', env


def test_aws_only_the_purge_can_destroy_dedicated_keys() -> None:
    holders = [
        path.parent.name
        for path in sorted(_AWS.rglob("main.tf"))
        if path.parent.name != "kms" and "kms:ScheduleKeyDeletion" in _read(path)
    ]
    assert holders == ["gdpr"]
    purge = _block(_aws("gdpr"), 'data "aws_iam_policy_document" "purge"')
    statement = purge[purge.index('"ScheduleTenantKeyDestruction"') :]
    assert _attribute(statement, "resources") == "var.tenant_kms_key_arns"
    for env in _ENVS:
        passed = _attribute(_env_module(env, "aws_gdpr"), "tenant_kms_key_arns")
        assert passed == "values(module.aws_kms[0].tenant_key_arns)", env


def test_aws_dedicated_key_use_is_bound_to_its_tenant() -> None:
    api = _block(_aws("compute"), 'data "aws_iam_policy_document" "api"')
    condition = api[api.index("for_each = var.dedicated_tenant_key_arns") :]
    assert _attribute(condition, "variable") == '"kms:EncryptionContext:tenant"'
    assert _attribute(condition, "values") == "[statement.key]"


def test_aws_model_permission_names_the_model_the_code_calls() -> None:
    """El permiso y `OG_BEDROCK_MODEL_ID` salen de la misma variable, sin modelo fijo."""
    compute = _aws("compute")
    environment = _block(compute, "function_environment =")
    assert _attribute(environment, "OG_BEDROCK_MODEL_ID") == "var.bedrock_model_id"
    assert "settings.bedrock_model_id" in _read(_SRC / "adapters" / "aws" / "ai.py")
    assert _attribute(compute, "bedrock_source_model_arn").endswith(
        '::foundation-model/${local.bedrock_base_model_id}"'
    )
    assert not re.search(r"anthropic[.]claude-[a-z]+-[0-9]", compute)
    profile = _block(compute, 'data "aws_bedrock_inference_profile" "extraction"')
    assert _attribute(profile, "inference_profile_id") == "var.bedrock_model_id"
    function = _block(compute, 'resource "aws_lambda_function" "zip"')
    assert 'each.key != "api" || var.bedrock_model_id != ""' in function


def test_aws_model_permission_has_no_wildcard() -> None:
    compute = _aws("compute")
    grants = [s for s in _statements("compute", "api") if "bedrock:" in s[1]]
    assert len(grants) == 3
    assert all(actions == "bedrock:InvokeModel" for _, actions, _, _ in grants)
    assert all("*" not in resources for _, _, resources, _ in grants)
    for name in ("bedrock_source_model_arn", "bedrock_profile_model_arns"):
        assert not re.search(rf'{name}[^\n]*[*]"', compute), name
    assert compute.count("bedrock:InvokeModel") == 3


@pytest.mark.parametrize(
    ("model", "accepted"),
    [
        ("", True),
        ("anthropic.claude-ejemplo-1-v1:0", True),
        ("us.anthropic.claude-ejemplo-1-v1:0", True),
        ("eu.anthropic.claude-ejemplo-1", True),
        ("*", False),
        ("anthropic.claude-*", False),
        ("global.anthropic.claude-ejemplo-1", False),
        ("anthropic.claude-ejemplo-1 ", False),
        ("anthropic.claude-ejemplo-1\n", False),
        ("arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-ejemplo-1", False),
        ("REEMPLAZAR-id-de-modelo-o-perfil-de-inferencia", False),
    ],
)
def test_aws_the_model_variable_only_admits_claude_models_and_geographic_profiles(
    model: str, accepted: bool
) -> None:
    """Aplica en Python la validación de Terraform."""
    variable = _block(_aws("compute", "variables.tf"), 'variable "bedrock_model_id"')
    found = re.search(r'regex\("(.+?)", var', variable)
    assert found
    # En RE2 `$` es el final del texto (`\Z` en Python).
    pattern = found[1].removesuffix("$") + r"\Z"
    assert (model == "" or bool(re.search(pattern, model))) is accepted


@pytest.mark.parametrize("env", _ENVS)
def test_aws_the_model_variable_is_wired_the_same_everywhere(env: str) -> None:
    body = _env_module(env, "aws_compute")
    assert _attribute(body, "bedrock_model_id") == "var.aws_bedrock_model_id"
    declared = _read(_TERRAFORM / "envs" / env / "variables.tf")
    assert _attribute(_block(declared, 'variable "aws_bedrock_model_id"'), "default") == '""'
    example = _read(_TERRAFORM / "envs" / env / "terraform.tfvars.example")
    assert _attribute(example, "aws_bedrock_model_id").startswith('"REEMPLAZAR-')


def test_aws_saga_is_off_and_creates_nothing() -> None:
    for module in ("compute", "observability"):
        variable = _block(_aws(module, "variables.tf"), 'variable "enable_saga"')
        assert _attribute(variable, "default") == "false", module
    for env in _ENVS:
        variables = _read(_TERRAFORM / "envs" / env / "variables.tf")
        assert _attribute(_block(variables, 'variable "aws_enable_saga"'), "default") == "false"
        example = _read(_TERRAFORM / "envs" / env / "terraform.tfvars.example")
        assert "aws_enable_saga" not in example
        orchestration = _env_module(env, "aws_orchestration")
        assert _attribute(orchestration, "count") == (
            "local.deploy_aws && var.aws_enable_saga ? 1 : 0"
        )
        for module in ("aws_compute", "aws_observability"):
            assert _attribute(_env_module(env, module), "enable_saga") == "var.aws_enable_saga"
    # Step Functions solo se declara en el módulo que se apaga entero.
    for path in sorted(_AWS.rglob("*.tf")):
        if path.parent.name != "orchestration":
            assert 'resource "aws_sfn_' not in _read(path), path
    for name in ("saga_failures", "saga_timeouts"):
        alarm = _block(_aws("observability"), f'resource "aws_cloudwatch_metric_alarm" "{name}"')
        assert _attribute(alarm, "count") == "var.enable_saga ? 1 : 0"
    compute = _aws("compute")
    assert "var.enable_saga ? { OG_STATE_MACHINE_ARN = var.state_machine_arn } : {}" in compute
    # La API nunca pasa el token de reanudación: no hay permiso sobre Step Functions.
    assert "states:" not in compute
    assert "resume_token" not in _read(_HANDLERS)


def test_aws_every_zip_function_is_code_signed() -> None:
    for name in ("zip", "identity_trigger"):
        body = _block(_aws("compute"), f'resource "aws_lambda_function" "{name}"')
        assert _attribute(body, "code_signing_config_arn") == (
            "aws_lambda_code_signing_config.this.arn"
        )
    for env in _ENVS:
        assert _attribute(_env_module(env, "aws_compute"), "code_signing_policy").startswith(
            '"Enforce"'
        )


def _module_name(path: Path) -> str:
    parts = path.relative_to(_SRC.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _imports(tree: ast.Module, module: str, is_package: bool) -> dict[str, str]:
    """Nombre local -> nombre completo, incluidas las importaciones dentro de funciones."""
    package = module.split(".") if is_package else module.split(".")[:-1]
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            source = ".".join([*base, *([node.module] if node.module else [])])
            for alias in node.names:
                found[alias.asname or alias.name] = f"{source}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                found[name] = alias.name if alias.asname else name
    return found


def _handlers_that_align() -> set[str]:
    """Manejadores que llegan a una llamada `.align`, derivados del código.

    Grafo de referencias entre las definiciones de nivel de módulo de todo el paquete
    (salvo `adapters`), resuelto por las importaciones: sigue funciones y clases de un
    módulo a otro. Es una sobreaproximación: basta con nombrar la definición.
    """
    imports: dict[str, str] = {}
    references: dict[str, set[str]] = {}
    reaching: set[str] = set()
    for path in sorted(_SRC.rglob("*.py")):
        if "adapters" in path.relative_to(_SRC).parts:
            continue
        module = _module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        local = _imports(tree, module, path.name == "__init__.py")
        imports.update({f"{module}.{name}": target for name, target in local.items()})
        definitions: dict[str, ast.stmt] = {}
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                definitions[node.name] = node
            elif isinstance(node, ast.Assign | ast.AnnAssign):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                definitions.update({t.id: node for t in targets if isinstance(t, ast.Name)})
        names = {**{name: f"{module}.{name}" for name in definitions}, **local}
        for name, node in definitions.items():
            used = references.setdefault(f"{module}.{name}", set())
            for child in ast.walk(node):
                if isinstance(child, ast.Name) and child.id in names:
                    used.add(names[child.id])
                elif isinstance(child, ast.Attribute):
                    if child.attr == "align":
                        reaching.add(f"{module}.{name}")
                    head, _, tail = ast.unparse(child).partition(".")
                    if head in names:
                        used.add(f"{names[head]}.{tail}")

    def resolve(name: str) -> str:
        """Sigue reexportaciones y alias de módulo hasta la definición."""
        for _ in range(10):
            if name in references:
                break
            parts = name.split(".")
            for cut in range(len(parts), 0, -1):
                prefix = ".".join(parts[:cut])
                if prefix in imports:
                    name = ".".join([imports[prefix], *parts[cut:]])
                    break
            else:
                break
        return name

    assert reaching, "ninguna definición llama a .align"
    resolved = {name: {resolve(u) for u in used} for name, used in references.items()}
    while more := {name for name, used in resolved.items() if used & reaching} - reaching:
        reaching |= more
    prefix = f"{_module_name(_HANDLERS)}."
    handlers = set(re.findall(r"(?m)^def (\w+)\(event", _read(_HANDLERS)))
    return {name for name in handlers if prefix + name in reaching}


def test_aws_the_functions_that_align_use_the_vision_artifact() -> None:
    compute = _aws("compute")
    declared = set(re.findall(r'"(\w+)"', _attribute(compute, "vision_handlers")))
    assert declared == _handlers_that_align()
    function = _block(compute, 'resource "aws_lambda_function" "zip"')
    assert _attribute(function, "s3_key") == (
        "contains(local.vision_functions, each.key) ? var.vision_zip_s3_key : each.value.s3_key"
    )
    for env in _ENVS:
        passed = _attribute(_env_module(env, "aws_compute"), "vision_zip_s3_key")
        assert passed == "var.aws_vision_zip_s3_key", env
        example = _read(_TERRAFORM / "envs" / env / "terraform.tfvars.example")
        assert _attribute(example, "aws_vision_zip_s3_key").endswith('.zip"'), env
        functions = _block(example, "aws_zip_functions =")
        for name, body in re.findall(r'"([a-z-]+)" = \{([^}]*)\}', functions):
            handler = re.search(r'handler\s*=\s*"([^"]+)"', body)
            assert handler, (env, name)
            aligns = handler[1].removeprefix(_HANDLER_PREFIX) in declared
            assert ("s3_key" in body) is not aligns, (env, name)


def test_aws_artifact_keys_are_guarded_by_preconditions() -> None:
    distinct = "each.value.s3_key!=var.vision_zip_s3_key"
    expected = {
        "zip": [
            'each.key!="api"||var.bedrock_model_id!=""',
            "(contains(local.vision_functions,each.key)"
            "?var.vision_zip_s3_key!=null&&each.value.s3_key==null"
            ":each.value.s3_key!=null)",
            f"contains(local.vision_functions,each.key)||{distinct}",
        ],
        "identity_trigger": ["each.value.s3_key!=null", distinct],
    }
    for name, conditions in expected.items():
        body = _block(_aws("compute"), f'resource "aws_lambda_function" "{name}"')
        found = [_expression(p, "condition") for p in _blocks(body, "precondition")]
        assert found == conditions, name


def test_aws_client_uploads_are_write_once() -> None:
    storage = _aws("storage")
    assert _attribute(storage, "write_once_buckets") == '["documents", "biometrics"]'
    policy = _block(storage, 'data "aws_iam_policy_document" "baseline"')
    statement = policy[policy.index('"DenyClientOverwrite"') :]
    conditions = [
        (_expression(c, "test"), _expression(c, "variable"), _expression(c, "values"))
        for c in _blocks(statement, "condition")
    ]
    # Todo lo que no firme en la cabecera (URL prefirmada o formulario POST): el servidor sí
    # sobrescribe.
    assert conditions == [
        ('"StringNotEquals"', '"s3:authType"', '["REST-HEADER"]'),
        ('"Null"', '"s3:authType"', '["false"]'),
        ('"Null"', '"s3:if-none-match"', '["true"]'),
    ]
    for name in ("documents", "biometrics"):
        bucket = _block(storage, f"{name} =")
        assert _attribute(bucket, "versioning") == "true", name


def _code_class(module: str, name: str) -> str:
    source = _read(_SRC / "adapters" / "aws" / module)
    start = source.index(f"class {name}(")
    end = source.find("\nclass ", start + 1)
    return source[start:] if end == -1 else source[start:end]


@pytest.mark.parametrize(
    ("table", "writer"),
    [
        ("core", "DynamoDbIdempotencyStore"),
        ("core_protected", "DynamoDbIdempotencyStore"),
        ("locks", "DynamoDbMutexLock"),
    ],
)
def test_aws_ttl_attribute_is_the_one_the_code_writes(table: str, writer: str) -> None:
    written = set(re.findall(r'"(\w*expires_at)": ', _code_class("persistence.py", writer)))
    assert len(written) == 1, written
    resource = _block(_aws("data"), f'resource "aws_dynamodb_table" "{table}"')
    ttl = _block(resource, "ttl")
    assert _attribute(ttl, "attribute_name").strip('"') == written.pop()
    assert _attribute(ttl, "enabled") == "true"


def test_aws_event_rule_matches_the_source_the_code_sends() -> None:
    sent = re.findall(r'"Source": "([^"]+)"', _read(_SRC / "adapters" / "aws" / "orchestration.py"))
    assert len(sent) == 1, sent
    rule = _block(_aws("observability"), 'resource "aws_cloudwatch_event_rule" "capture_all"')
    asl = re.findall(r'Source\s*=\s*"([^"]+)"', _aws("orchestration"))
    base, saga = re.search(
        r"source = concat\(\[(.*?)\], var\.enable_saga \? \[(.*?)\]", rule
    ).groups()
    assert re.findall(r'"([^"]+)"', base) == sent
    assert set(re.findall(r'"([^"]+)"', saga)) == set(asl)
    # Sin filtro por tipo de detalle: la regla copia todos los eventos.
    assert "detail-type" not in rule


def test_aws_expiry_sweep_is_scheduled() -> None:
    assert 'event.get("mode") != "EXPIRY_SWEEP"' in _read(_HANDLERS)
    compute = _aws("compute")
    rule = _block(compute, 'resource "aws_cloudwatch_event_rule" "expiry_sweep"')
    assert _attribute(rule, "schedule_expression") == "var.expiry_schedule_expression"
    assert _attribute(rule, "state") == '"ENABLED"'
    assert "is_enabled" not in rule
    target = _block(compute, 'resource "aws_cloudwatch_event_target" "expiry_sweep"')
    assert _attribute(target, "arn") == "aws_lambda_function.zip[each.key].arn"
    assert _attribute(target, "input") == 'jsonencode({ mode = "EXPIRY_SWEEP" })'
    assert 'k if k == "expire-sessions"' in compute
    variables = _aws("compute", "variables.tf")
    default = _block(variables, 'variable "expiry_schedule_expression"')
    assert _attribute(default, "default") == '"rate(15 minutes)"'


def test_aws_every_reader_of_the_tenant_list_receives_it() -> None:
    handlers = _read(_HANDLERS)
    readers = set()
    for match in re.finditer(r"load_settings\(\)\.tenant_ids", handlers):
        readers.add(re.findall(r"(?m)^def (\w+)\(", handlers[: match.start()])[-1])
    assert readers == {"_purge_sweep", "expire_sessions"}
    others = [
        path.name
        for path in _SRC.rglob("*.py")
        if ".tenant_ids" in _read(path) and path.name not in {"config.py", _HANDLERS.name}
    ]
    # El único otro lector es el manejador de Google.
    assert others == ["entrypoints.py"]
    receivers = {
        name for name, variables in _function_environment().items() if "OG_TENANT_IDS" in variables
    }
    assert receivers == {"gdpr-purge", "expire-sessions"}


def test_aws_client_tenant_map_has_the_shape_the_adapter_reads() -> None:
    adapter = _read(_SRC / "adapters" / "aws" / "tenant_config.py")
    read = re.search(r'Key=\{"PK": "([^"]+)", "SK": f"([^"{]+)\{key\}"\}', adapter)
    assert read
    assert 'item["value"]' in adapter
    key = re.search(r'config\.get\(f"([^"{]+)\{client_id\}([^"]+)"\)', _read(_HANDLERS))
    assert key
    item = _block(_aws("identity"), 'resource "aws_dynamodb_table_item" "client_tenant"')
    assert _attribute(item, "for_each") == "aws_cognito_user_pool_client.tenant"
    assert _attribute(item, "hash_key") == '"PK"'
    assert _attribute(item, "range_key") == '"SK"'
    assert _attribute(item, "PK") == f'{{ S = "{read[1]}" }}'
    assert _attribute(item, "SK") == f'{{ S = "{read[2]}{key[1]}${{each.value.id}}{key[2]}" }}'
    assert _attribute(item, "value") == "{ S = local.tenant_clients[each.key].tenant }"
    for env in _ENVS:
        body = _env_module(env, "aws_identity")
        assert _attribute(body, "core_table_name") == "module.aws_data[0].core_table_name"


def test_aws_scheduler_can_use_the_key_of_the_failure_queue() -> None:
    policy = _block(_aws("gdpr"), 'resource "aws_iam_role_policy" "scheduler"')
    statement = policy[policy.index('"kms:Decrypt"') - 80 :]
    assert '"kms:GenerateDataKey"' in statement
    assert _attribute(statement, "Resource") == "[var.kms_key_arn]"


def test_aws_each_tenant_has_a_requester_and_a_reviewer_client() -> None:
    identity = _aws("identity")
    assert _expression(identity, "client_roles") == '["requester","reviewer"]'
    clients = _block(identity, "tenant_clients =")
    assert re.sub(r"\s+", "", clients) == (
        "forpairinsetproduct(var.tenant_ids,local.client_roles):"
        '"${pair[0]}-${pair[1]}"=>{tenant=pair[0],role=pair[1]}'
    )
    client = _block(identity, 'resource "aws_cognito_user_pool_client" "tenant"')
    assert _attribute(client, "name") == '"${local.name}-tenant-${each.key}"'
    assert identity.count('resource "aws_cognito_user_pool_client"') == 2  # más el cliente SRP
    outputs = _aws("identity", "outputs.tf")
    everyone = _block(outputs, 'output "all_client_ids"')
    assert _expression(everyone, "value") == (
        "[forclientinaws_cognito_user_pool_client.tenant:client.id]"
    )
    assert "client_secret" not in _block(outputs, 'output "tenant_client_ids"')


@pytest.mark.parametrize("env", _ENVS)
def test_aws_tenants_and_usage_plans_must_match(env: str) -> None:
    main = _read(_TERRAFORM / "envs" / env / "main.tf")
    guard = _block(main, 'resource "terraform_data" "tenant_plans_match"')
    assert _attribute(_block(guard, "precondition"), "condition") == (
        "sort(keys(var.tenants)) == sort(keys(var.aws_tenant_usage_plans))"
    )
    assert _attribute(guard, "count") == "local.deploy_aws ? 1 : 0"


def test_aws_only_empty_seal_markers_expire_after_a_day() -> None:
    storage = _aws("storage")
    lifecycle = _block(storage, 'resource "aws_s3_bucket_lifecycle_configuration" "this"')
    rules = {
        _attribute(rule, "id").strip('"'): rule
        for rule in _blocks(lifecycle, "content")
        if re.search(r"(?m)^\s*id\s*=", rule)
    }
    seal = rules["expire-empty-seal-markers"]
    for rule in (seal, rules["expired-delete-markers"]):
        assert _attribute(rule, "status") == '"Enabled"'
    assert re.sub(r"\s+", "", _block(seal, "filter")) == "object_size_less_than=1"
    assert _attribute(_block(seal, "expiration"), "days") == "1"
    assert _attribute(_block(seal, "noncurrent_version_expiration"), "noncurrent_days") == "1"
    markers = rules["expired-delete-markers"]
    assert re.sub(r"\s+", "", _block(markers, "expiration")) == "expired_object_delete_marker=true"
    condition = "for_each = contains(local.write_once_buckets, each.key) ? [1] : []"
    assert lifecycle.count(condition) == 2
    # La URL de subida no puede durar más que la marca.
    config = (_SRC / "config.py").read_text(encoding="utf-8")
    maximum = re.search(r'"PRESIGN_TTL_SECONDS", 900, minimum=60, maximum=([\d_]+)', config)
    assert maximum and int(maximum[1]) < 86_400


def test_aws_a_single_failed_expiry_sweep_raises_the_alarm() -> None:
    alarm = _block(_aws("observability"), 'resource "aws_cloudwatch_metric_alarm" "lambda_errors"')
    assert _attribute(alarm, "evaluation_periods") == 'each.key == "expire-sessions" ? 1 : 2'
    assert "datapoints_to_alarm" not in alarm
    variables = _aws("observability", "variables.tf")
    threshold = _block(variables, 'variable "lambda_error_threshold"')
    assert _attribute(threshold, "default") == "0"


@pytest.mark.parametrize("env", _ENVS)
def test_aws_every_tenant_reaches_the_modules(env: str) -> None:
    for module, expected in (
        ("aws_compute", "keys(var.tenants)"),
        ("aws_identity", "toset(keys(var.tenants))"),
    ):
        assert _attribute(_env_module(env, module), "tenant_ids") == expected, module


# ---------------------------------------------------------------------------
# Retención legal
# ---------------------------------------------------------------------------


def test_the_document_lifecycle_is_not_shorter_than_the_longest_retention_period() -> None:
    """En producción los documentos no vencen por edad: ningún plazo puede quedar corto."""
    main = _read(_TERRAFORM / "envs" / "prd" / "main.tf")
    assert re.findall(r"(?m)^\s*document_retention_days\s*=\s*(\S+)", main) == ["null", "null"]

    for cloud in ("aws", "gcp"):
        text = _read(_TERRAFORM / "modules" / cloud / "storage" / "variables.tf")
        body = _block(text, 'variable "document_retention_days"')
        assert _attribute(body, "default").split()[0] == "null"


# ---------------------------------------------------------------------------
# Políticas de alerta de Google
# ---------------------------------------------------------------------------


def test_gcp_every_metric_filter_names_its_resource_type() -> None:
    """Cloud Monitoring exige en una condición de umbral la métrica y el tipo de recurso."""
    filters = [
        line
        for path in sorted((_TERRAFORM / "modules" / "gcp").rglob("*.tf"))
        for line in _read(path).splitlines()
        if "metric.type=" in line
    ]
    assert filters, "no se encontró ningún filtro de métrica en modules/gcp"
    assert [line.strip() for line in filters if "resource.type=" not in line] == []

    policy = _block(
        _read(_TERRAFORM / "modules" / "gcp" / "gdpr" / "main.tf"),
        'resource "google_monitoring_alert_policy" "purge_failures"',
    )
    assert r"resource.type=\"cloud_run_job\"" in policy


def test_gcp_the_scope_alert_watches_the_service_and_the_jobs() -> None:
    text = _gcp("observability")
    metric = _block(text, 'resource "google_logging_metric" "tenant_scope_mismatch"')
    decrypt = _block(text, 'resource "google_logging_metric" "decryption_failures"')
    for kind in ("cloud_run_revision", "cloud_run_job"):
        assert kind in _attribute(metric, "filter") and kind in _attribute(decrypt, "filter")
    scope = _block(text, 'resource "google_monitoring_alert_policy" "tenant_scope_mismatch"')
    assert _attribute(scope, "for_each") == 'toset(["cloud_run_job", "cloud_run_revision"])'
    assert 'resource.type=\\"${conditions.value}\\"' in scope
    failures = _block(text, 'resource "google_monitoring_alert_policy" "decryption_failures"')
    assert "cloud_run_revision" in failures and "cloud_run_job" not in failures


@pytest.mark.parametrize("env", _ENVS)
def test_gcp_the_log_level_keeps_the_security_warnings(env: str) -> None:
    level = _attribute(_env_module(env, "gcp_compute"), "log_level").strip('"')
    assert level in {"DEBUG", "INFO", "WARNING"}


# ---------------------------------------------------------------------------
# Señales de seguridad en AWS
# ---------------------------------------------------------------------------


def _security_signals() -> set[str]:
    return {value for name, value in vars(observability).items() if name.startswith("EVENT_")}


def test_aws_the_security_signals_are_the_ones_the_code_reports() -> None:
    declared = _attribute(_aws("observability"), "security_signals")
    assert set(re.findall(r'"([a-z_]+)"', declared)) == _security_signals()


def test_aws_each_security_signal_has_a_filter_and_an_alarm_on_the_same_metric() -> None:
    text = _aws("observability")
    metric_filter = _block(text, 'resource "aws_cloudwatch_log_metric_filter" "security_signals"')
    alarm = _block(text, 'resource "aws_cloudwatch_metric_alarm" "security_signals"')

    assert "setproduct(local.security_signals, keys(var.function_log_group_names))" in metric_filter
    assert _attribute(metric_filter, "pattern") == (
        r'"{ $.fields.event = \"${each.value.signal}\" }"'
    )
    transformation = _block(metric_filter, "metric_transformation")
    assert _attribute(transformation, "name") == '"${local.name}-${each.value.signal}"'
    assert _attribute(alarm, "metric_name") == '"${local.name}-${each.key}"'
    namespace = "var.custom_metric_namespace"
    assert _attribute(transformation, "namespace") == namespace
    assert _attribute(alarm, "namespace") == namespace
    assert _attribute(alarm, "for_each") == "local.security_signals"
    assert _attribute(alarm, "alarm_actions") == "[aws_sns_topic.alarms.arn]"
    assert "dimensions" not in transformation and "dimensions" not in alarm
    # Una alarma con otro umbral, otra comparación u otro valor existe pero no avisa nunca.
    assert _attribute(metric_filter, "log_group_name") == (
        "var.function_log_group_names[each.value.function]"
    )
    assert _attribute(transformation, "value") == '"1"'
    assert _attribute(alarm, "statistic") == '"Sum"'
    assert _attribute(alarm, "threshold") == "0"
    assert _attribute(alarm, "comparison_operator") == '"GreaterThanThreshold"'
    assert _attribute(alarm, "treat_missing_data") == '"notBreaching"'


def test_aws_the_function_log_groups_cover_every_function() -> None:
    outputs = _read(_TERRAFORM / "modules" / "aws" / "compute" / "outputs.tf")
    groups = _block(outputs, 'output "log_group_names"')
    assert _attribute(groups, "value") == (
        "{ for k, v in aws_cloudwatch_log_group.functions : k => v.name }"
    )


@pytest.mark.parametrize("env", _ENVS)
def test_aws_observability_receives_the_function_log_groups(env: str) -> None:
    groups = _attribute(_env_module(env, "aws_observability"), "function_log_group_names")
    assert groups == "module.aws_compute[0].log_group_names"


@pytest.mark.parametrize("signal", sorted(_security_signals()))
def test_aws_the_log_line_carries_the_signal_where_the_filter_looks(signal: str) -> None:
    """El filtro de CloudWatch lee `$.fields.event` de la línea que escribe `JsonFormatter`."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(observability.JsonFormatter())
    observability.get_logger("security")
    logger = logging.getLogger("onboarding_generico.security")
    previous = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        observability.report_security_event(signal, tenant_id="acme", detail="texto fijo")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)

    assert json.loads(stream.getvalue())["fields"]["event"] == signal
