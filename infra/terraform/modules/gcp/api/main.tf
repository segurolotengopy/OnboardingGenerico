# ---------------------------------------------------------------------------
# API Gateway de GCP.
#
# BRECHA FUNCIONAL CENTRAL
# ------------------------
# GCP API Gateway NO tiene equivalente al Lambda Authorizer: no hay forma de
# ejecutar codigo arbitrario por peticion en el gateway. Solo admite
# autenticacion DECLARATIVA: claves de API, cuentas de servicio con JWT firmado,
# y validacion de JWT contra emisores configurados mediante `x-google-issuer` y
# `x-google-jwks_uri` en el documento OpenAPI.
#
# Consecuencia de diseno: la autorizacion (resolver tenant, aplicar politicas,
# comprobar tier) vive como MIDDLEWARE DENTRO DEL CLOUD RUN, no en el gateway.
# Esto es en realidad mas portable, porque saca la autorizacion del adaptador de
# infraestructura y la lleva al nucleo. El gateway solo verifica que el token
# esta firmado por el emisor correcto y tiene la audiencia correcta.
#
# PROVIDER: los recursos google_api_gateway_* han vivido historicamente solo en
# el provider `google-beta`. Este modulo los declara con `provider =
# google-beta` de forma explicita. Verifique la version de su provider antes de
# asumir que estan en el estable.
# ---------------------------------------------------------------------------

locals {
  name = "og-${var.env}"

  # Rutas POST de api/openapi.yaml, con su operationId y el codigo de exito. El
  # contrato publica `/healthz` en la raiz y el resto bajo `/v1`.
  post_routes = {
    "/v1/sessions"                       = { operation_id = "createSession", success = "201" }
    "/v1/sessions/{sessionId}/uploads"   = { operation_id = "requestUpload", success = "201" }
    "/v1/sessions/{sessionId}/artifacts" = { operation_id = "submitDocument", success = "200" }
    "/v1/sessions/{sessionId}/liveness"  = { operation_id = "startLiveness", success = "201" }
    "/v1/sessions/{sessionId}/selfie"    = { operation_id = "submitSelfie", success = "200" }
    "/v1/sessions/{sessionId}/decision"  = { operation_id = "resolveDecision", success = "200" }
    "/v1/reviews:next"                   = { operation_id = "assignNextReview", success = "200" }
    "/v1/reviews:resolve"                = { operation_id = "resolveReview", success = "200" }
    "/v1/subjects:relationship-ended"    = { operation_id = "recordRelationshipEnd", success = "200" }
  }

  session_id_parameter = {
    name     = "sessionId"
    in       = "path"
    required = true
    type     = "string"
  }

  # OpenAPI 2.0 (Swagger): es el unico formato que acepta API Gateway de GCP.
  # Se construye con yamlencode para que las URLs de backend y el emisor sean
  # variables y no cadenas cableadas.
  openapi_document = yamlencode({
    swagger = "2.0"
    info = {
      title       = "${local.name}-api"
      version     = "1.0.0"
      description = "API del middleware de onboarding y eKYC."
    }
    schemes  = ["https"]
    produces = ["application/json"]
    consumes = ["application/json"]

    # Validacion declarativa del token de identidad de la cuenta de servicio del
    # comercio. La aplicacion lo verifica de nuevo y resuelve ahi el inquilino.
    securityDefinitions = {
      tenant_jwt = {
        authorizationUrl     = ""
        flow                 = "implicit"
        type                 = "oauth2"
        "x-google-issuer"    = var.jwt_issuer
        "x-google-jwks_uri"  = var.jwt_jwks_uri
        "x-google-audiences" = var.jwt_audience
      }
    }

    # Las imagenes NO pasan por el gateway: el cliente sube directamente a Cloud
    # Storage con una URL firmada.
    #
    # `address` es la URL base del servicio, sin ruta: con
    # APPEND_PATH_TO_ADDRESS la pasarela agrega la ruta de la peticion, y esa
    # misma URL es la audiencia del token con el que invoca a Cloud Run.
    paths = merge(
      {
        for path, route in local.post_routes : path => {
          post = {
            operationId = route.operation_id
            security    = [{ tenant_jwt = [] }]
            parameters  = [for parameter in [local.session_id_parameter] : parameter if strcontains(path, "{sessionId}")]
            "x-google-backend" = {
              address = var.composer_service_url
              # Menor que el timeout del servicio de Cloud Run, o el gateway
              # cortara antes de que el servicio responda.
              deadline         = var.backend_deadline_seconds
              path_translation = "APPEND_PATH_TO_ADDRESS"
            }
            responses = {
              (route.success) = { description = "Correcto" }
            }
          }
        }
      },
      {
        "/healthz" = {
          get = {
            operationId = "healthz"
            "x-google-backend" = {
              address          = var.composer_service_url
              deadline         = 10
              path_translation = "APPEND_PATH_TO_ADDRESS"
            }
            responses = {
              "200" = { description = "Servicio disponible" }
            }
          }
        }
      }
    )
  })
}

resource "google_api_gateway_api" "this" {
  provider = google-beta

  project      = var.project_id
  api_id       = "${local.name}-api"
  display_name = "Middleware de onboarding (${var.env})"

  labels = var.labels
}

resource "google_api_gateway_api_config" "this" {
  provider = google-beta

  project = var.project_id
  api     = google_api_gateway_api.this.api_id
  # El sufijo es un prefijo: la API genera el identificador final. Cada cambio
  # del documento crea una configuracion nueva, hasta 100 por API.
  api_config_id_prefix = "${local.name}-cfg-"

  openapi_documents {
    document {
      path     = "openapi.yaml"
      contents = base64encode(local.openapi_document)
    }
  }

  gateway_config {
    backend_config {
      # Cuenta de servicio con la que el gateway firma los tokens OIDC hacia
      # Cloud Run. Debe tener roles/run.invoker sobre el servicio.
      google_service_account = var.gateway_service_account_email
    }
  }

  labels = var.labels

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_api_gateway_gateway" "this" {
  provider = google-beta

  project      = var.project_id
  region       = var.region
  gateway_id   = "${local.name}-gw"
  api_config   = google_api_gateway_api_config.this.id
  display_name = "Pasarela del middleware (${var.env})"

  labels = var.labels

  depends_on = [google_api_gateway_api_config.this]
}

# ---------------------------------------------------------------------------
# Cuotas por tenant
#
# API Gateway de GCP no tiene planes de uso como los de AWS. La cuota se
# gestiona con Service Management sobre el servicio gestionado, y el control
# fino por tenant acaba viviendo en el propio middleware.
# PENDIENTE DE VERIFICAR: no existe un recurso de Terraform que configure
# cuotas por consumidor sobre un API Gateway gestionado. El limite global del
# servicio es de 10.000.000 unidades de cuota por cada 100 segundos.
# ---------------------------------------------------------------------------

resource "google_project_service" "required" {
  for_each = toset(var.required_services)

  project = var.project_id
  service = each.value

  disable_on_destroy = false
}
