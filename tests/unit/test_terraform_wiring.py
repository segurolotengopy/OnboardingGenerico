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

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_TERRAFORM = _ROOT / "infra" / "terraform"
_COMPUTE = _TERRAFORM / "modules" / "aws" / "compute" / "main.tf"
_CONFIG = _ROOT / "src" / "onboarding_generico" / "config.py"

#: Variables que Terraform pasa y que `config.py` todavía no lee. Lista explícita y cerrada.
#: `OG_FIRESTORE_DATABASE` y `OG_SIGNER_SERVICE_ACCOUNT` las agrega el trabajo G-cod
#: (código de Google) a `config.py`; al fusionarlo, ese trabajo las quita de aquí.
_VARIABLES_PENDING_IN_CONFIG: frozenset[str] = frozenset(
    {"OG_FIRESTORE_DATABASE", "OG_SIGNER_SERVICE_ACCOUNT"}
)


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
            "SIGNER_SERVICE_ACCOUNT",
        )
    )
    unknown = set(keys) - _config_variables() - _VARIABLES_PENDING_IN_CONFIG
    assert unknown == set(), f"Terraform pasa variables que el código no lee: {unknown}"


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
    persistence = _read(_GCP_ADAPTERS / "persistence.py")
    assert 'f"{self._settings.kms_key_alias}/cryptoKeys/tenant-{tenant_id.value}"' in persistence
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
        assert _attribute(gdpr, "enable_retention_sweep") == "false", env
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
    for path in _terraform_files():
        text = _read(path)
        assert not re.search(r'"all(Authenticated)?Users"', text), path


def test_gcp_runtime_and_purge_identities_have_separate_roles() -> None:
    identity = _gcp("identity")
    for role in ("documentai.apiUser", "aiplatform.user", "iam.serviceAccountTokenCreator"):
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


def test_gcp_purge_key_grants_have_keys_known_at_plan_time() -> None:
    grant = _block(_gcp("gdpr"), 'resource "google_kms_crypto_key_iam_member" "purge_shredding"')
    assert _attribute(grant, "for_each") == "var.tenant_key_ids"
    for env in _ENVS:
        passed = _attribute(_env_module(env, "gcp_gdpr"), "tenant_key_ids")
        assert passed == "module.gcp_kms[0].tenant_key_ids", env
