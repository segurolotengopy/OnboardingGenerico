# ---------------------------------------------------------------------------
# Capa de datos en Firestore (modo Native).
#
# POR QUE EL MODELO NO ES UN CALCO DEL DE DYNAMODB
# ------------------------------------------------
# El patron single-table de DynamoDB se apoya en tres cosas que Firestore no
# tiene: clave compuesta PK+SK con consultas de rango sobre la sort key, indices
# globales con proyeccion arbitraria, y `begins_with` sobre la sort key.
#
# El mapeo mas fiel es usar IDENTIFICADORES DE DOCUMENTO COMPUESTOS del estilo
# `TENANT#<t>#CASE#<c>` dentro de una coleccion plana, y hacer consultas de
# rango sobre `__name__`. Los identificadores se ordenan lexicograficamente, asi
# que eso reproduce `begins_with`.
#
# Si el modelo real fuera agresivamente single-table, el destino correcto seria
# Cloud Bigtable (row keys ordenadas, prefijos) o Cloud Spanner (el unico con
# change streams reales: orden garantizado y reproduccion de hasta 7 dias). Este
# modulo elige Firestore porque el volumen de un middleware de onboarding no lo
# justifica, pero la eleccion debe revisarse si el patron de acceso cambia.
#
# BASE DE DATOS POR TENANT
# ------------------------
# Firestore admite hasta 100 bases de datos por proyecto (ampliable). Ese es el
# unico aislamiento REAL de plano de datos disponible en GCP, y por eso los
# tenants premium reciben una base dedicada con IAM sobre el recurso `database`.
# No escala a miles de tenants; para el resto, el control primario es el cifrado
# por tenant con `tenant_id` como Associated Data.
# ---------------------------------------------------------------------------

locals {
  name = "og-${var.env}"

  premium_tenants = { for k, v in var.tenants : k => v if try(v.tier, "standard") == "premium" }

  # Llave CMEK efectiva de cada tenant premium: la suya si esta declarada, y si
  # no la de la plataforma. Un valor nulo significa cifrado gestionado por
  # Google, no ausencia de cifrado.
  premium_tenant_cmek_key_names = {
    for k, v in local.premium_tenants : k => try(var.tenant_cmek_key_names[k], var.cmek_key_name)
  }
}

# ---------------------------------------------------------------------------
# Base de datos compartida
# ---------------------------------------------------------------------------

resource "google_firestore_database" "shared" {
  project     = var.project_id
  name        = var.shared_database_name
  location_id = var.location_id
  type        = "FIRESTORE_NATIVE"

  concurrency_mode                  = "OPTIMISTIC"
  app_engine_integration_mode       = "DISABLED"
  point_in_time_recovery_enablement = var.enable_point_in_time_recovery ? "POINT_IN_TIME_RECOVERY_ENABLED" : "POINT_IN_TIME_RECOVERY_DISABLED"
  delete_protection_state           = var.enable_delete_protection ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"

  # Cloud KMS Autokey NO soporta Firestore, asi que la CMEK se declara aqui de
  # forma explicita. Recuerde que CMEK es cifrado en reposo a nivel de servicio:
  # NO es lo mismo que el cifrado de campo por tenant, que sigue siendo trabajo
  # de la aplicacion.
  # El proveedor expone la CMEK como bloque `cmek_config`, no como argumento
  # suelto. Sin llave declarada no se emite el bloque y la base queda con el
  # cifrado gestionado por Google.
  dynamic "cmek_config" {
    for_each = var.cmek_key_name == null ? [] : [var.cmek_key_name]
    content {
      kms_key_name = cmek_config.value
    }
  }
}

# ---------------------------------------------------------------------------
# Base de datos de plataforma (ADR-0023)
#
# Firestore no tiene IAM por coleccion. Lo que la API y la purga solo deben leer
# (configuracion y concesiones de inquilinos, catalogo, specs, mapa de clientes
# y registro de cambios del alta) vive en una base aparte: ahi solo escribe quien
# opera el alta. No lleva indices ni TTL: sus consultas no los necesitan.
# ---------------------------------------------------------------------------

resource "google_firestore_database" "platform" {
  project     = var.project_id
  name        = "${local.name}-platform"
  location_id = var.location_id
  type        = "FIRESTORE_NATIVE"

  concurrency_mode                  = "OPTIMISTIC"
  app_engine_integration_mode       = "DISABLED"
  point_in_time_recovery_enablement = var.enable_point_in_time_recovery ? "POINT_IN_TIME_RECOVERY_ENABLED" : "POINT_IN_TIME_RECOVERY_DISABLED"
  delete_protection_state           = var.enable_delete_protection ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"

  dynamic "cmek_config" {
    for_each = var.cmek_key_name == null ? [] : [var.cmek_key_name]
    content {
      kms_key_name = cmek_config.value
    }
  }

  # La cuota gratuita es de una sola base por proyecto, la primera que se crea:
  # que sea la de operacion, que concentra el trafico.
  depends_on = [google_firestore_database.shared]
}

# ---------------------------------------------------------------------------
# Bases de datos dedicadas por tenant premium
# ---------------------------------------------------------------------------

resource "google_firestore_database" "tenant" {
  for_each = local.premium_tenants

  project     = var.project_id
  name        = "${local.name}-t-${each.key}"
  location_id = var.location_id
  type        = "FIRESTORE_NATIVE"

  concurrency_mode                  = "OPTIMISTIC"
  app_engine_integration_mode       = "DISABLED"
  point_in_time_recovery_enablement = var.enable_point_in_time_recovery ? "POINT_IN_TIME_RECOVERY_ENABLED" : "POINT_IN_TIME_RECOVERY_DISABLED"
  delete_protection_state           = var.enable_delete_protection ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"

  dynamic "cmek_config" {
    for_each = local.premium_tenant_cmek_key_names[each.key] == null ? [] : [local.premium_tenant_cmek_key_names[each.key]]
    content {
      kms_key_name = cmek_config.value
    }
  }
}

# Aislamiento real de plano de datos: la cuenta de servicio del tenant solo
# tiene el rol sobre SU base de datos. Esto si lo aplica la plataforma.
resource "google_project_iam_member" "tenant_database_access" {
  for_each = {
    for k, v in local.premium_tenants : k => v
    if try(var.tenant_service_account_emails[k], null) != null
  }

  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${var.tenant_service_account_emails[each.key]}"

  # ADVERTENCIA: esta condicion acota el acceso al RECURSO base de datos, no a
  # documentos concretos dentro de ella. Es lo maximo que permite IAM en GCP.
  condition {
    title       = "solo-base-de-datos-del-tenant"
    description = "Limita el acceso a la base de datos dedicada del tenant ${each.key}."
    # Igualdad exacta: un prefijo daria a `acme` la base de `acme-2`.
    expression = "resource.name == 'projects/${var.project_id}/databases/${local.name}-t-${each.key}'"
  }
}

# Lectura y escritura del runtime, limitadas a la base compartida (operacion).
# Sin la condicion, el rol alcanzaria tambien la base de plataforma.
resource "google_project_iam_member" "runtime_database_access" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${var.runtime_service_account_email}"

  condition {
    title       = "solo-base-compartida"
    description = "Limita el acceso del runtime a la base de datos compartida."
    expression  = "resource.name == 'projects/${var.project_id}/databases/${google_firestore_database.shared.name}'"
  }
}

# El runtime solo LEE la base de plataforma.
resource "google_project_iam_member" "runtime_platform_access" {
  project = var.project_id
  role    = "roles/datastore.viewer"
  member  = "serviceAccount:${var.runtime_service_account_email}"

  condition {
    title       = "solo-lectura-de-plataforma"
    description = "Limita la lectura del runtime a la base de datos de plataforma."
    expression  = "resource.name == 'projects/${var.project_id}/databases/${google_firestore_database.platform.name}'"
  }
}

# Unica escritura sobre la base de plataforma: las personas o el grupo que
# operan el alta de inquilinos. La lista nace vacia.
resource "google_project_iam_member" "provisioning_operator" {
  for_each = toset(var.provisioning_operator_members)

  project = var.project_id
  role    = "roles/datastore.user"
  member  = each.value

  condition {
    title       = "alta-en-base-de-plataforma"
    description = "Limita al operador del alta a la base de datos de plataforma."
    expression  = "resource.name == 'projects/${var.project_id}/databases/${google_firestore_database.platform.name}'"
  }
}

# ---------------------------------------------------------------------------
# Mapa cliente -> inquilino
#
# Cada comercio se identifica con una cuenta de servicio de Google; el `sub` de
# su token es el identificador unico de esa cuenta. La aplicacion resuelve el
# inquilino con la clave de configuracion `google/clients/<sub>/tenant_id`, que
# en Firestore es este documento. No guarda secretos. Un `sub` sin documento no
# tiene inquilino.
# ---------------------------------------------------------------------------

resource "google_firestore_document" "client_tenant" {
  for_each = var.client_subjects

  project     = var.project_id
  database    = google_firestore_database.platform.name
  collection  = "platform_config"
  document_id = "google:clients:${each.key}:tenant_id"
  fields      = jsonencode({ value = { stringValue = each.value } })

  lifecycle {
    precondition {
      condition     = contains(keys(var.tenants), each.value)
      error_message = "client_subjects nombra un inquilino que no figura en tenants."
    }
  }
}

# ---------------------------------------------------------------------------
# Politica de TTL
#
# Un solo campo TTL por grupo de colecciones; maximo 1.000 configuraciones a
# nivel de campo por base de datos.
#
# ADVERTENCIA: el TTL NO borra subcolecciones. Si se modela
# /casos/{c}/documentos/{d}, expirar el caso deja las subcolecciones huerfanas.
# Por eso el modelo de este repositorio es de COLECCIONES PLANAS con
# identificadores compuestos, no jerarquico.
# ---------------------------------------------------------------------------

# Solo las claves de idempotencia caducan: el codigo escribe `expires_at` como
# marca de tiempo. Los expedientes nunca llevan caducidad. El mutex (`locks`)
# guarda `expires_at` como entero, que el TTL no admite.
resource "google_firestore_field" "idempotency_ttl" {
  project    = var.project_id
  database   = google_firestore_database.shared.name
  collection = "idempotency"
  field      = "expires_at"

  ttl_config {}

  # El campo no se consulta: sin indices.
  index_config {}
}

# ---------------------------------------------------------------------------
# Indices
#
# Solo los que exigen las consultas de adapters/gcp/persistence.py. Las
# colecciones cuelgan de `tenants/{tenant}/`, por eso el ambito es COLLECTION.
# ---------------------------------------------------------------------------

# list_by_state: `state ==`, `created_at <` y orden por `created_at`.
resource "google_firestore_index" "sessions_by_state" {
  project     = var.project_id
  database    = google_firestore_database.shared.name
  collection  = "sessions"
  query_scope = "COLLECTION"

  fields {
    field_path = "state"
    order      = "ASCENDING"
  }

  fields {
    field_path = "created_at"
    order      = "ASCENDING"
  }
}

# audit_trail: `session_id ==` y orden por `sequence`.
resource "google_firestore_index" "audit_by_session" {
  project     = var.project_id
  database    = google_firestore_database.shared.name
  collection  = "audit"
  query_scope = "COLLECTION"

  fields {
    field_path = "session_id"
    order      = "ASCENDING"
  }

  fields {
    field_path = "sequence"
    order      = "ASCENDING"
  }
}

# Cola de revision humana: `state ==`, orden por `priority` descendente y
# `created_at` ascendente.
resource "google_firestore_index" "reviews_queue" {
  project     = var.project_id
  database    = google_firestore_database.shared.name
  collection  = "reviews"
  query_scope = "COLLECTION"

  fields {
    field_path = "state"
    order      = "ASCENDING"
  }

  fields {
    field_path = "priority"
    order      = "DESCENDING"
  }

  fields {
    field_path = "created_at"
    order      = "ASCENDING"
  }
}

# El agregado completo de la sesion no se consulta: indexarlo gasta entradas de
# indice (tope de 40.000 por documento).
resource "google_firestore_field" "session_aggregate_exemption" {
  project    = var.project_id
  database   = google_firestore_database.shared.name
  collection = "sessions"
  field      = "aggregate"

  index_config {}
}
