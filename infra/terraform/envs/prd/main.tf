# ---------------------------------------------------------------------------
# Entorno prd.
#
# Perfil: todo lo que en dev se apaga por coste, aqui se enciende por
# obligacion.
#
#   - prevent_destroy en los datos y en las llaves (protect_from_destroy = true
#     en el modulo de datos; las llaves de Cloud KMS lo llevan siempre porque el
#     servicio no permite borrarlas).
#   - PITR en las tablas de AWS (en Firestore esta apagada) y proteccion de
#     borrado en tablas y bases de datos.
#   - Object Lock en modo COMPLIANCE: la retencion no puede eludirla nadie, ni
#     el root de la cuenta. Es irreversible por objeto.
#   - Bucket Lock bloqueado en Cloud Storage: tambien irreversible.
#   - Retencion de logs de 400 dias, alineada con el bucket _Required de Cloud
#     Logging y por encima de los 90 dias de historial de Step Functions.
#   - Instancias minimas mayores que cero para eliminar el arranque en frio.
#   - WAF activo y sin volcado de datos de ejecucion a los logs.
#
# ANTES DE APLICAR POR PRIMERA VEZ, lea las advertencias de irreversibilidad en
# los README de los modulos aws/storage, gcp/storage y aws/kms.
#
# Orden de aplicacion recomendado (ver README de infra/terraform):
#   1. kms  2. networking  3. data + storage  4. identity  5. compute
#   6. observability  7. orchestration  8. api  9. gdpr
# Terraform resuelve las dependencias solo; el orden importa cuando se aplica
# por objetivos (`-target`) tras un fallo parcial.
# ---------------------------------------------------------------------------

terraform {
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.60"
    }
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = "~> 8.12"
    }
  }
}

# ---------------------------------------------------------------------------
# Providers
#
# Las etiquetas obligatorias del proyecto se aplican una sola vez, aqui, con
# default_tags. Los modulos solo agregan las especificas del recurso
# (data-classification, tenant-id).
# ---------------------------------------------------------------------------

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = {
      project               = "onboarding-generico"
      env                   = var.env
      owner                 = var.owner
      "data-classification" = "internal"
      "cost-center"         = var.cost_center
    }
  }
}

provider "google" {
  project = var.gcp_project_id
  region  = var.gcp_region

  default_labels = local.common_labels
}

provider "google-beta" {
  project = var.gcp_project_id
  region  = var.gcp_region

  default_labels = local.common_labels
}

data "aws_caller_identity" "current" {}

locals {
  deploy_aws = contains(["aws", "both"], var.cloud_provider)
  deploy_gcp = contains(["gcp", "both"], var.cloud_provider)

  # Las etiquetas de GCP solo admiten minusculas, digitos, guiones y guiones
  # bajos: por eso `data-classification` usa guion bajo aqui.
  common_labels = {
    project             = "onboarding-generico"
    env                 = var.env
    owner               = var.owner
    data_classification = "internal"
    cost_center         = var.cost_center
  }

  # Funciones de los pasos de la saga. Sus manejadores aun no existen: con la saga
  # encendida y sin declararlas se usa el ARN que les corresponderia por nombre.
  aws_saga_function_arns = {
    for name in [
      "plan-resolver", "preprocess", "ocr", "field-extraction", "face-match", "liveness",
      "risk-scoring", "human-review-dispatch", "decision-recorder",
      ] : name => try(
      module.aws_compute[0].function_arns[name],
      "arn:aws:lambda:${var.aws_region}:${data.aws_caller_identity.current.account_id}:function:og-${var.env}-${name}",
    )
  }

  # ARN construido a mano para romper la dependencia circular entre
  # observability (que lo vigila) y orchestration (que publica en el bus).
  parent_state_machine_arn = "arn:aws:states:${var.aws_region}:${data.aws_caller_identity.current.account_id}:stateMachine:og-${var.env}-onboarding-saga"

  # Misma tecnica para el rol tenant-scoped: kms le concede un grant por tenant,
  # identity depende de data y storage, y data depende de kms. Construir el ARN
  # a partir del nombre conocido rompe ese ciclo.
  tenant_scoped_role_arn = "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/og-${var.env}-tenant-scoped"

  # Nombres de bucket construidos a mano por la misma razon: identity necesita
  # los nombres y storage necesita la cuenta de servicio de identity.
  gcp_bucket_names = [
    "og-${var.env}-documents-${var.gcp_project_id}",
    "og-${var.env}-biometrics-${var.gcp_project_id}",
    "og-${var.env}-staging-${var.gcp_project_id}",
  ]
}

# ===========================================================================
# AWS
# ===========================================================================

# `tenants` y `aws_tenant_usage_plans` deben nombrar los mismos inquilinos: sin plan no hay
# clave de API (el gateway responde 403) y un plan de mas entrega una clave sin inquilino.
resource "terraform_data" "tenant_plans_match" {
  count = local.deploy_aws ? 1 : 0

  lifecycle {
    precondition {
      condition     = sort(keys(var.tenants)) == sort(keys(var.aws_tenant_usage_plans))
      error_message = "tenants y aws_tenant_usage_plans deben nombrar exactamente los mismos inquilinos."
    }
  }
}

module "aws_kms" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/kms"

  env     = var.env
  tenants = var.tenants
  # Ventana maxima: el crypto-shredding de un tenant debe poder revertirse si la
  # solicitud resulta ser fraudulenta o erronea.
  deletion_window_in_days    = 30
  key_administrator_arns     = var.key_administrator_arns
  tenant_grant_principal_arn = local.tenant_scoped_role_arn
}

module "aws_networking" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/networking"

  env             = var.env
  aws_region      = var.aws_region
  private_subnets = var.aws_private_subnets

  # Apagados: las funciones no se conectan a la VPC (docs/16 §4.7), asi que los endpoints de
  # interfaz se pagarian sin uso. Vuelva a `true` cuando se pase `vpc_config` al modulo de
  # computo.
  enable_interface_endpoints = false
  # El NAT solo da salida a Internet a lo que corra dentro de la VPC. Hoy las funciones corren
  # fuera de ella (ningun entorno pasa `vpc_config`) y pueden salir a Internet con el valor que sea.
  enable_nat_gateway = var.enable_internet_egress
}

module "aws_data" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/data"

  env         = var.env
  kms_key_arn = module.aws_kms[0].platform_key_arn

  enable_point_in_time_recovery = true
  enable_deletion_protection    = true
  # Activa la variante de la tabla con lifecycle prevent_destroy. NO cambie este
  # valor sobre una tabla con datos: fuerza destruccion y recreacion.
  protect_from_destroy = true
}

module "aws_storage" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/storage"

  env         = var.env
  kms_key_arn = module.aws_kms[0].platform_key_arn

  # Sin vencimiento por edad: el plazo legal corre desde el fin de la relacion y lo aplica la
  # purga. No lo convierta en variable.
  document_retention_days  = null
  biometric_retention_days = var.biometric_retention_days
  staging_retention_days   = 7

  # COMPLIANCE: nadie puede eludir la retencion, ni el root de la cuenta. Es
  # IRREVERSIBLE por objeto. La unica forma de dejar esta evidencia ilegible es
  # el crypto-shredding de la CMK del tenant.
  evidence_object_lock_mode = "COMPLIANCE"
  evidence_retention_years  = var.evidence_retention_years

  allow_force_destroy = false
}

module "aws_identity" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/identity"

  env        = var.env
  aws_region = var.aws_region

  pre_token_generation_lambda_arn = module.aws_compute[0].identity_trigger_function_arns["pre-token-generation"]
  tenant_ids                      = toset(keys(var.tenants))
  core_table_name                 = module.aws_data[0].core_table_name

  tenant_table_arns  = [module.aws_data[0].core_table_arn]
  tenant_bucket_arns = module.aws_storage[0].tenant_scoped_bucket_arns

  mfa_configuration          = "ON"
  advanced_security_mode     = "ENFORCED"
  enable_deletion_protection = true

  platform_role_trusted_principals = var.platform_role_trusted_principals

  provisioning_operator_principals = var.aws_provisioning_operator_principals
  # Cuentas ajenas admitidas y segundo factor del operador (docs/16 §5).
  provisioning_operator_trusted_accounts = var.aws_provisioning_operator_trusted_accounts
  provisioning_operator_require_mfa      = var.aws_provisioning_operator_require_mfa
  core_table_arn                         = module.aws_data[0].core_table_arn
  capabilities_table_arn                 = module.aws_data[0].capabilities_table_arn
  specs_bucket_arn                       = module.aws_storage[0].specs_bucket_arn
  platform_kms_key_arn                   = module.aws_kms[0].platform_key_arn
}

module "aws_compute" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/compute"

  bedrock_model_id = var.aws_bedrock_model_id

  env = var.env
  # Valor de partida sujeto al perfilado descrito en el README de aws/compute.
  # El rango real de Lambda es 128 a 10240 MB y la vCPU es proporcional a la
  # memoria: el optimo se mide, no se hereda.
  inference_memory_mb = var.inference_memory_mb
  log_retention_days  = 400
  log_level           = "INFO"

  zip_functions         = var.aws_zip_functions
  container_functions   = var.aws_container_functions
  artifacts_bucket_name = var.aws_artifacts_bucket_name
  vision_zip_s3_key     = var.aws_vision_zip_s3_key
  code_signing_policy   = "Enforce" # ADR-0018: sin firma valida no se despliega

  core_table_arn         = module.aws_data[0].core_table_arn
  capabilities_table_arn = module.aws_data[0].capabilities_table_arn
  locks_table_arn        = module.aws_data[0].locks_table_arn
  keystore_table_arn     = module.aws_data[0].keystore_table_arn

  documents_bucket_name  = module.aws_storage[0].documents_bucket_name
  documents_bucket_arn   = module.aws_storage[0].documents_bucket_arn
  biometrics_bucket_name = module.aws_storage[0].biometrics_bucket_name
  biometrics_bucket_arn  = module.aws_storage[0].biometrics_bucket_arn
  specs_bucket_name      = module.aws_storage[0].specs_bucket_name
  specs_bucket_arn       = module.aws_storage[0].specs_bucket_arn

  cognito_user_pool_id       = module.aws_identity[0].user_pool_id
  cognito_allowed_client_ids = module.aws_identity[0].all_client_ids

  event_bus_name = module.aws_observability[0].event_bus_name
  event_bus_arn  = module.aws_observability[0].event_bus_arn

  tenant_ids                = keys(var.tenants)
  dedicated_tenant_key_arns = module.aws_kms[0].tenant_key_arns

  expiry_schedule_expression = var.aws_expiry_schedule_expression

  enable_saga       = var.aws_enable_saga
  state_machine_arn = var.aws_enable_saga ? local.parent_state_machine_arn : null

  platform_kms_key_arn = module.aws_kms[0].platform_key_arn
}

module "aws_observability" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/observability"

  env                      = var.env
  enable_saga              = var.aws_enable_saga
  parent_state_machine_arn = var.aws_enable_saga ? local.parent_state_machine_arn : null
  core_table_name          = module.aws_data[0].core_table_name
  api_name                 = "og-${var.env}-api"
  api_stage_name           = "v1"

  monitored_function_names     = module.aws_compute[0].function_names
  function_log_group_names     = module.aws_compute[0].log_group_names
  log_retention_days           = 400
  event_archive_retention_days = 730
  alarm_email_subscriptions    = var.alarm_email_subscriptions
}

module "aws_orchestration" {
  # Primer despliegue sin orquestador.
  count  = local.deploy_aws && var.aws_enable_saga ? 1 : 0
  source = "../../modules/aws/orchestration"

  env = var.env

  plan_resolver_function_arn         = local.aws_saga_function_arns["plan-resolver"]
  preprocess_function_arn            = local.aws_saga_function_arns["preprocess"]
  ocr_function_arn                   = local.aws_saga_function_arns["ocr"]
  field_extraction_function_arn      = local.aws_saga_function_arns["field-extraction"]
  face_match_function_arn            = local.aws_saga_function_arns["face-match"]
  liveness_function_arn              = local.aws_saga_function_arns["liveness"]
  risk_scoring_function_arn          = local.aws_saga_function_arns["risk-scoring"]
  human_review_dispatch_function_arn = local.aws_saga_function_arns["human-review-dispatch"]
  decision_recorder_function_arn     = local.aws_saga_function_arns["decision-recorder"]

  invokable_function_arns = values(local.aws_saga_function_arns)
  event_bus_arn           = module.aws_observability[0].event_bus_arn
  event_bus_name          = module.aws_observability[0].event_bus_name

  # Debe cubrir fin de semana, festivo y escalado a compliance. El tiempo de
  # espera no se factura: solo se paga la transicion.
  human_review_timeout_seconds = 604800 # 7 dias
  log_retention_days           = 400
  log_level                    = "ERROR"
  # NUNCA true en produccion: volcaria punteros y metadatos de PII a CloudWatch.
  include_execution_data = false
}

module "aws_api" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/api"

  env = var.env

  authorizer_function_arn = module.aws_compute[0].function_arns["authorizer"]
  api_function_arn        = module.aws_compute[0].function_arns["api"]
  api_function_invoke_arn = module.aws_compute[0].function_invoke_arns["api"]

  tenant_usage_plans           = var.aws_tenant_usage_plans
  authorizer_cache_ttl_seconds = 0 # sin cache: la revocacion rige en la peticion siguiente
  enable_waf                   = true
  # Registro de acceso, con la IP de origen: dato personal con plazo de 90 dias (docs/12 §2;
  # decision del titular del 01/01/2027).
  log_retention_days = 90
}

module "aws_gdpr" {
  count  = local.deploy_aws ? 1 : 0
  source = "../../modules/aws/gdpr"

  env                   = var.env
  core_table_arn        = module.aws_data[0].core_table_arn
  core_table_stream_arn = module.aws_data[0].core_table_stream_arn

  purge_function_arn       = module.aws_compute[0].function_arns["gdpr-purge"]
  purge_function_name      = module.aws_compute[0].function_names["gdpr-purge"]
  purge_function_role_name = module.aws_compute[0].execution_role_names["gdpr-purge"]

  erasable_bucket_arns = [
    module.aws_storage[0].documents_bucket_arn,
    module.aws_storage[0].biometrics_bucket_arn,
  ]
  keystore_table_arn  = module.aws_data[0].keystore_table_arn
  tenant_kms_key_arns = values(module.aws_kms[0].tenant_key_arns)

  alarms_topic_arn = module.aws_observability[0].alarms_topic_arn
  kms_key_arn      = module.aws_kms[0].platform_key_arn

  enable_retention_sweep = true
}

# ===========================================================================
# GCP
# ===========================================================================

module "gcp_kms" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/kms"

  project_id = var.gcp_project_id
  env        = var.env
  location   = var.gcp_region
  tenants    = { for k, v in var.tenants : k => { tier = v.tier } }

  runtime_service_account_email = module.gcp_identity[0].runtime_service_account_email
  tenant_service_account_emails = module.gcp_identity[0].tenant_service_account_emails

  # 30 dias, el valor por defecto de Cloud KMS. El plazo admite de 24 horas a 120 dias y queda
  # fijo desde la creacion de la clave (https://docs.cloud.google.com/kms/docs/key-states,
  # consultada el 01/01/2027).
  destroy_scheduled_duration = "2592000s"
  labels                     = local.common_labels
}

module "gcp_identity" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/identity"

  project_id = var.gcp_project_id
  env        = var.env
  tenants    = { for k, v in var.tenants : k => { tier = v.tier } }

  tenant_scoped_bucket_names = local.gcp_bucket_names
  oidc_issuer_uri            = var.gcp_oidc_issuer_uri
  oidc_audience              = var.gcp_oidc_audience
}

module "gcp_networking" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/networking"

  project_id = var.gcp_project_id
  env        = var.env
  region     = var.gcp_region

  compute_subnet_cidr      = var.gcp_compute_subnet_cidr
  enable_psc_google_apis   = true
  compute_service_accounts = [module.gcp_identity[0].runtime_service_account_email]
}

module "gcp_data" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/data"

  project_id  = var.gcp_project_id
  env         = var.env
  location_id = var.gcp_firestore_location

  shared_database_name = "og-${var.env}-shared"

  tenants                       = { for k, v in var.tenants : k => { tier = v.tier } }
  tenant_service_account_emails = module.gcp_identity[0].tenant_service_account_emails
  cmek_key_name                 = module.gcp_kms[0].platform_key_id
  client_subjects               = var.gcp_client_subjects
  provisioning_operator_members = var.gcp_provisioning_operator_members

  # Apagada por decision del titular (23/12/2026): lo purgado debe desaparecer
  # de inmediato, sin la ventana de 7 dias de la recuperacion a un punto en el tiempo.
  enable_point_in_time_recovery = false
  enable_delete_protection      = true

  runtime_service_account_email = module.gcp_identity[0].runtime_service_account_email
}

module "gcp_storage" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/storage"

  project_id         = var.gcp_project_id
  env                = var.env
  location           = var.gcp_storage_location
  bucket_name_suffix = var.gcp_project_id
  cmek_key_name      = module.gcp_kms[0].platform_key_id

  # Sin vencimiento por edad: el plazo legal corre desde el fin de la relacion y lo aplica la
  # purga. No lo convierta en variable.
  document_retention_days  = null
  biometric_retention_days = var.biometric_retention_days
  staging_retention_days   = 7

  evidence_retention_years = var.evidence_retention_years
  # IRREVERSIBLE: una politica bloqueada solo puede alargarse, y el bucket no
  # podra borrarse hasta que expire la retencion de todos sus objetos.
  lock_evidence_retention = true
  allow_force_destroy     = false

  runtime_service_account_email = module.gcp_identity[0].runtime_service_account_email
  labels                        = local.common_labels
}

module "gcp_compute" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/compute"

  project_id = var.gcp_project_id
  env        = var.env
  region     = var.gcp_region

  runtime_service_account_email = module.gcp_identity[0].runtime_service_account_email
  services                      = var.gcp_services
  jobs                          = var.gcp_jobs
  image_names                   = var.gcp_image_names

  vpc_network_name = module.gcp_networking[0].network_name
  vpc_subnet_name  = module.gcp_networking[0].compute_subnet_name

  firestore_database_name          = module.gcp_data[0].shared_database_name
  firestore_platform_database_name = module.gcp_data[0].platform_database_name
  documents_bucket_name            = module.gcp_storage[0].documents_bucket_name
  biometrics_bucket_name           = module.gcp_storage[0].biometrics_bucket_name
  platform_kms_key_id              = module.gcp_kms[0].platform_key_id
  kms_key_ring_id                  = module.gcp_kms[0].key_ring_id

  # Los mismos valores que valida la pasarela (modulo gcp/api).
  oidc_issuer   = var.gcp_oidc_issuer_uri
  oidc_jwks_uri = var.gcp_jwks_uri
  oidc_audience = var.gcp_oidc_audience

  documentai_processor_id = var.gcp_documentai_processor_id
  documentai_location     = var.gcp_documentai_location
  vertex_model_id         = var.gcp_vertex_model_id
  vertex_location         = var.gcp_vertex_location
  tenant_ids              = keys(var.tenants)
  dedicated_tenant_ids    = module.gcp_kms[0].dedicated_tenant_ids

  # La misma cuenta que recibe el modulo gcp/api.
  gateway_service_account_email = module.gcp_identity[0].gateway_service_account_email

  log_level                  = "INFO"
  enable_deletion_protection = true
  labels                     = local.common_labels
}

module "gcp_orchestration" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/orchestration"

  project_id = var.gcp_project_id
  env        = var.env
  region     = var.gcp_region

  # Primer despliegue sin orquestador.
  enable_saga = false

  runtime_service_account_email  = module.gcp_identity[0].runtime_service_account_email
  workflow_service_account_email = module.gcp_identity[0].runtime_service_account_email
  composer_service_url           = module.gcp_compute[0].service_urls["composer"]
  composer_service_name          = module.gcp_compute[0].service_names["composer"]
  extraction_service_url         = module.gcp_compute[0].service_urls["extraction"]
  biometrics_service_url         = module.gcp_compute[0].service_urls["biometrics"]
  review_service_url             = module.gcp_compute[0].service_urls["review"]

  firestore_database_name = module.gcp_data[0].shared_database_name
  cmek_key_name           = module.gcp_kms[0].platform_key_id

  # LOG_ALL_CALLS registraria cuerpos de peticion con metadatos de PII.
  call_log_level       = "LOG_ERRORS_ONLY"
  event_retention_days = 31 # maximo del servicio
  labels               = local.common_labels
}

module "gcp_api" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/api"

  project_id = var.gcp_project_id
  env        = var.env
  region     = var.gcp_region

  composer_service_url          = module.gcp_compute[0].service_urls["composer"]
  gateway_service_account_email = module.gcp_identity[0].gateway_service_account_email

  jwt_issuer   = var.gcp_oidc_issuer_uri
  jwt_jwks_uri = var.gcp_jwks_uri
  jwt_audience = var.gcp_oidc_audience

  labels = local.common_labels
}

module "gcp_observability" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/observability"

  project_id = var.gcp_project_id
  env        = var.env

  # Mismo valor que en gcp_orchestration.
  enable_saga = false

  audit_log_retention_days = 3650
  long_term_sink_bucket    = module.gcp_storage[0].evidence_bucket_name
  # Los audit configs los declara gcp/identity: dejar solo uno evita conflictos
  # de propiedad del recurso.
  enable_audit_config  = false
  alert_email_channels = var.alarm_email_subscriptions
}

module "gcp_gdpr" {
  count  = local.deploy_gcp ? 1 : 0
  source = "../../modules/gcp/gdpr"

  project_id = var.gcp_project_id
  env        = var.env
  region     = var.gcp_region

  purge_image                     = module.gcp_compute[0].gateway_service_image
  purge_service_account_email     = module.gcp_identity[0].purge_service_account_email
  scheduler_service_account_email = module.gcp_identity[0].purge_service_account_email
  environment                     = module.gcp_compute[0].common_environment
  dispatcher_service_name         = module.gcp_compute[0].service_names["composer"]

  firestore_database_name          = module.gcp_data[0].shared_database_name
  firestore_platform_database_name = module.gcp_data[0].platform_database_name
  erasable_bucket_names            = module.gcp_storage[0].tenant_scoped_bucket_names
  evidence_bucket_name             = module.gcp_storage[0].evidence_bucket_name
  tenant_key_ids                   = module.gcp_kms[0].tenant_key_ids

  dead_letter_topic_id     = module.gcp_orchestration[0].domain_events_dlq_topic_id
  notification_channel_ids = values(module.gcp_observability[0].notification_channel_ids)

  # La concesion de `svc-gdpr` la escribe el alta de cada inquilino.
  enable_retention_sweep = var.gcp_enable_retention_sweep
  enable_expiry_sweep    = var.gcp_enable_expiry_sweep
  labels                 = local.common_labels
}
