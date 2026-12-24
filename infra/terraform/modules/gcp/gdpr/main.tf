# ---------------------------------------------------------------------------
# Derecho de supresion y retencion en GCP.
#
# Mismo problema que en AWS, con dos agravantes propios de GCP:
#
#   1. El borrado suave de Cloud Storage esta ACTIVO POR DEFECTO y retiene los
#      objetos 7 dias. El modulo gcp/storage lo desactiva; si alguien lo
#      reactiva, el borrado deja de ser borrado sin que nada falle.
#   2. Firestore con Eventarc NO permite reproducir el stream historico. Si el
#      trigger falla o no existia cuando se creo la solicitud, no hay forma de
#      rebobinar. PENDIENTE: la aplicacion no recibe solicitudes de supresion
#      (no existe `/internal/erasure-requested`) y el barrido programado no las
#      lee: solo aplica la retencion a las sesiones.
#
# Y la tension de fondo es la misma: la evidencia bajo Bucket Lock NO puede
# borrarse. La unica via es el crypto-shredding de la llave del tenant, con la
# ventana de destroy_scheduled_duration de Cloud KMS (30 dias por defecto).
# ---------------------------------------------------------------------------

locals {
  name = "og-${var.env}"
}

# ---------------------------------------------------------------------------
# Job de purga
#
# Ejecuta el barrido de retencion sobre los inquilinos de OG_TENANT_IDS con la
# imagen de la API. El barrido programado queda apagado por defecto.
# ---------------------------------------------------------------------------

resource "google_cloud_run_v2_job" "purge" {
  name     = "${local.name}-gdpr-purge"
  project  = var.project_id
  location = var.region

  deletion_protection = var.enable_deletion_protection

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = var.purge_service_account_email

      # Un job admite hasta 7 dias; una purga masiva de un tenant grande puede
      # tardar horas iterando versiones de objetos.
      timeout     = "${var.purge_timeout_seconds}s"
      max_retries = var.purge_max_retries

      containers {
        image = var.purge_image
        # La imagen de la API arranca el servidor: el job necesita su propio comando.
        command = ["python"]
        args    = ["-m", "onboarding_generico.handlers.gcp.jobs", "retention-sweep"]

        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }

        dynamic "env" {
          for_each = var.environment
          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }

  labels = merge(var.labels, { "data-classification" = "restricted" })
}

# ---------------------------------------------------------------------------
# Permisos de la identidad de purga
#
# La destruccion de llaves es exclusiva de esta identidad. El borrado de objetos
# y documentos no: el runtime tambien lo tiene (objectUser y datastore.user).
# ---------------------------------------------------------------------------

resource "google_storage_bucket_iam_member" "purge_object_admin" {
  for_each = toset(var.erasable_bucket_names)

  bucket = each.value
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${var.purge_service_account_email}"
}

# Sobre el bucket WORM solo puede crear: la evidencia de la purga es evidencia.
resource "google_storage_bucket_iam_member" "purge_evidence_creator" {
  bucket = var.evidence_bucket_name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${var.purge_service_account_email}"
}

resource "google_project_iam_member" "purge_firestore" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${var.purge_service_account_email}"

  condition {
    title       = "solo-base-compartida"
    description = "Limita la purga a la base de datos compartida."
    expression  = "resource.name == 'projects/${var.project_id}/databases/${var.firestore_database_name}'"
  }
}

# La purga solo LEE la base de plataforma (configuracion y concesiones).
resource "google_project_iam_member" "purge_platform_access" {
  project = var.project_id
  role    = "roles/datastore.viewer"
  member  = "serviceAccount:${var.purge_service_account_email}"

  condition {
    title       = "solo-lectura-de-plataforma"
    description = "Limita la lectura de la purga a la base de datos de plataforma."
    expression  = "resource.name == 'projects/${var.project_id}/databases/${var.firestore_platform_database_name}'"
  }
}

# El crypto-shredding es la ultima linea: destruir la llave del tenant deja
# ilegible lo que no puede borrarse. El rol se concede solo sobre las llaves de
# tenant, nunca sobre la de plataforma.
resource "google_kms_crypto_key_iam_member" "purge_shredding" {
  # Las claves del mapa son los tenant_id, conocidos al planificar; los
  # identificadores de llave no lo son.
  for_each = var.tenant_key_ids

  crypto_key_id = each.value
  role          = "roles/cloudkms.admin"
  member        = "serviceAccount:${var.purge_service_account_email}"
}

# ---------------------------------------------------------------------------
# Disparo por evento: solicitud de supresion escrita en Firestore
#
# PENDIENTE: la aplicacion no expone la ruta de destino. No active
# `enable_eventarc_trigger` hasta que exista.
#
# ADVERTENCIA: Eventarc sobre Firestore no garantiza orden y no permite
# reproduccion, y ningun otro mecanismo lee hoy estas solicitudes.
# ---------------------------------------------------------------------------

resource "google_eventarc_trigger" "erasure_requested" {
  count = var.enable_eventarc_trigger ? 1 : 0

  name     = "${local.name}-erasure-requested"
  project  = var.project_id
  location = var.region

  matching_criteria {
    attribute = "type"
    value     = "google.cloud.firestore.document.v1.created"
  }

  matching_criteria {
    attribute = "database"
    value     = var.firestore_database_name
  }

  matching_criteria {
    attribute = "document"
    operator  = "match-path-pattern"
    value     = "${var.erasure_requests_collection}/{requestId}"
  }

  # Eventarc no puede ejecutar un job directamente: dispara un servicio de Cloud
  # Run que lanza la ejecucion del job. Es un salto mas que en AWS, donde el
  # stream invoca la Lambda directamente.
  destination {
    cloud_run_service {
      service = var.dispatcher_service_name
      region  = var.region
      path    = "/internal/erasure-requested"
    }
  }

  service_account = var.purge_service_account_email

  transport {
    pubsub {
      topic = var.dead_letter_topic_id
    }
  }

  labels = var.labels
}

# ---------------------------------------------------------------------------
# Barrido programado
#
# Purga las sesiones incompletas y vencidas por retencion. No lee solicitudes de
# supresion.
# ---------------------------------------------------------------------------

resource "google_cloud_run_v2_job_iam_member" "scheduler_invoker" {
  count = var.enable_retention_sweep ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.purge.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${var.scheduler_service_account_email}"
}

resource "google_cloud_scheduler_job" "retention_sweep" {
  count = var.enable_retention_sweep ? 1 : 0

  name        = "${local.name}-retention-sweep"
  project     = var.project_id
  region      = var.region
  description = "Barrido de retencion de las sesiones. No lee solicitudes de supresion."
  schedule    = var.retention_sweep_schedule
  time_zone   = var.retention_sweep_timezone

  attempt_deadline = "320s"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "10s"
    max_backoff_duration = "300s"
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.purge.name}:run"

    oauth_token {
      service_account_email = var.scheduler_service_account_email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
}

# ---------------------------------------------------------------------------
# Vencimiento de sesiones
#
# Sin este barrido un alta abandonada no pasa a EXPIRED y la purga no la trata
# como incompleta. Usa la misma imagen, identidad y variables que la purga; solo
# lee y escribe en Firestore. El disparador queda apagado por defecto.
# ---------------------------------------------------------------------------

resource "google_cloud_run_v2_job" "expire" {
  name     = "${local.name}-expire"
  project  = var.project_id
  location = var.region

  deletion_protection = var.enable_deletion_protection

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = var.purge_service_account_email
      timeout         = "3600s"
      max_retries     = var.purge_max_retries

      containers {
        image   = var.purge_image
        command = ["python"]
        args    = ["-m", "onboarding_generico.handlers.gcp.jobs", "expire"]

        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }

        dynamic "env" {
          for_each = var.environment
          content {
            name  = env.key
            value = env.value
          }
        }
      }
    }
  }

  labels = merge(var.labels, { "data-classification" = "restricted" })
}

resource "google_cloud_run_v2_job_iam_member" "expiry_invoker" {
  count = var.enable_expiry_sweep ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.expire.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${var.scheduler_service_account_email}"
}

resource "google_cloud_scheduler_job" "expiry_sweep" {
  count = var.enable_expiry_sweep ? 1 : 0

  name        = "${local.name}-expiry-sweep"
  project     = var.project_id
  region      = var.region
  description = "Vence las sesiones sin decidir."
  schedule    = var.expiry_sweep_schedule
  time_zone   = var.retention_sweep_timezone

  attempt_deadline = "320s"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "10s"
    max_backoff_duration = "300s"
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.expire.name}:run"

    oauth_token {
      service_account_email = var.scheduler_service_account_email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
}

# ---------------------------------------------------------------------------
# Alertas de cumplimiento
#
# Una purga que falla en silencio es un incumplimiento normativo, no un
# incidente operativo menor.
# ---------------------------------------------------------------------------

resource "google_logging_metric" "purge_failures" {
  project     = var.project_id
  name        = "${local.name}-gdpr-purge-failures"
  description = "Fallos de la purga de datos personales y del vencimiento de sesiones."

  filter = "resource.type=\"cloud_run_job\" AND (resource.labels.job_name=\"${google_cloud_run_v2_job.purge.name}\" OR resource.labels.job_name=\"${google_cloud_run_v2_job.expire.name}\") AND severity>=ERROR"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }
}

resource "google_monitoring_alert_policy" "purge_failures" {
  project      = var.project_id
  display_name = "${local.name}: fallo de purga o de vencimiento"
  combiner     = "OR"

  documentation {
    content   = "La purga de datos personales o el vencimiento de sesiones fallo; el nombre del job esta en el registro. Sin vencimiento, las sesiones abandonadas no llegan a purgarse. Cada solicitud sin atender es un plazo legal corriendo. Revise si el fallo afecta a objetos de Cloud Storage, a documentos de Firestore o al crypto-shredding, y recuerde que el borrado suave debe estar desactivado para que un borrado sea un borrado."
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Cualquier fallo de purga o de vencimiento"

    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.purge_failures.name}\" AND resource.type=\"cloud_run_job\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = var.notification_channel_ids
}

resource "google_monitoring_alert_policy" "erasure_backlog" {
  count = var.dead_letter_subscription_id == null ? 0 : 1

  project      = var.project_id
  display_name = "${local.name}: solicitudes de supresion sin entregar"
  combiner     = "OR"

  documentation {
    content   = "Hay eventos de supresion en la suscripcion de mensajes fallidos. Firestore con Eventarc no permite reproducir el stream y el barrido programado no lee solicitudes: si estos mensajes se pierden, hay que atenderlas a mano."
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Mensajes sin confirmar en la cola de fallos"

    condition_threshold {
      filter          = "metric.type=\"pubsub.googleapis.com/subscription/num_undelivered_messages\" AND resource.type=\"pubsub_subscription\" AND resource.labels.subscription_id=\"${var.dead_letter_subscription_id}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "300s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  notification_channels = var.notification_channel_ids
}
