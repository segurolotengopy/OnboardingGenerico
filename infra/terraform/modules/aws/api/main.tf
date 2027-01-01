# ---------------------------------------------------------------------------
# API Gateway REST: fachada del middleware.
#
# Todas las rutas van por integracion AWS_PROXY a la funcion de la API. La saga, cuando se
# encienda, no tiene ruta propia: la arranca la aplicacion.
#
# El tenant NUNCA se toma del cuerpo de la peticion. Sale del contexto del
# autorizador, que lo deriva del token validado.
#
# NOTA DE PORTABILIDAD: se usa un Lambda Authorizer porque en AWS existe. GCP
# API Gateway no admite autorizadores de codigo arbitrario, asi que la logica de
# autorizacion debe vivir en el nucleo y este autorizador debe ser una capa
# delgada que la invoque. Si la logica se cablea aqui, el adaptador de GCP
# queda sin equivalente.
# ---------------------------------------------------------------------------

data "aws_region" "current" {}
data "aws_partition" "current" {}

locals {
  name      = "og-${var.env}"
  partition = data.aws_partition.current.partition
  region    = data.aws_region.current.name
}

resource "aws_api_gateway_rest_api" "this" {
  name        = "${local.name}-api"
  description = "API del middleware de onboarding y eKYC (${var.env})."

  endpoint_configuration {
    types = var.endpoint_type == "PRIVATE" ? ["PRIVATE"] : [var.endpoint_type]
  }

  # Las imagenes no pasan por el gateway: se suben con URL prefirmada a S3.
  # Este limite existe solo para payloads JSON de metadatos.
  minimum_compression_size = 1024

  tags = var.tags

  lifecycle {
    create_before_destroy = true
  }
}

# ---------------------------------------------------------------------------
# Autorizador
# ---------------------------------------------------------------------------

resource "aws_iam_role" "authorizer_invocation" {
  name = "${local.name}-apigw-authorizer"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "sts:AssumeRole"
        Principal = { Service = "apigateway.amazonaws.com" }
      }
    ]
  })

  tags = var.tags
}

resource "aws_iam_role_policy" "authorizer_invocation" {
  name = "${local.name}-apigw-authorizer-policy"
  role = aws_iam_role.authorizer_invocation.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["lambda:InvokeFunction"]
        Resource = [var.authorizer_function_arn]
      }
    ]
  })
}

resource "aws_api_gateway_authorizer" "tenant" {
  name        = "${local.name}-tenant-authorizer"
  rest_api_id = aws_api_gateway_rest_api.this.id
  type        = "REQUEST"

  authorizer_uri         = "arn:${local.partition}:apigateway:${local.region}:lambda:path/2015-03-31/functions/${var.authorizer_function_arn}/invocations"
  authorizer_credentials = aws_iam_role.authorizer_invocation.arn
  identity_source        = "method.request.header.Authorization"

  # La cache del autorizador ahorra invocaciones, pero retrasa la revocacion:
  # un token revocado sigue siendo aceptado hasta que expire la entrada. En eKYC
  # conviene un TTL corto. Cero desactiva la cache.
  authorizer_result_ttl_in_seconds = var.authorizer_cache_ttl_seconds
}

# ---------------------------------------------------------------------------
# Rutas que atiende `api_sessions` (`api/openapi.yaml`)
#
# La etapa ya se llama `v1`: los recursos cuelgan de la raiz y la ruta publica queda en
# `/v1/sessions`, sin repetir el prefijo.
# ---------------------------------------------------------------------------

locals {
  session_actions = toset(["artifacts", "liveness", "selfie", "decision", "uploads"])

  # Rutas POST protegidas, con el identificador de su recurso.
  post_routes = merge(
    {
      "sessions"        = aws_api_gateway_resource.root["sessions"].id
      "reviews:next"    = aws_api_gateway_resource.root["reviews:next"].id
      "reviews:resolve" = aws_api_gateway_resource.root["reviews:resolve"].id

      "subjects:relationship-ended" = aws_api_gateway_resource.root["subjects:relationship-ended"].id
    },
    { for k, v in aws_api_gateway_resource.session_action : k => v.id },
  )
}

resource "aws_api_gateway_resource" "root" {
  for_each = toset([
    "sessions",
    "reviews:next",
    "reviews:resolve",
    "subjects:relationship-ended",
    "healthz",
  ])

  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_rest_api.this.root_resource_id
  path_part   = each.key
}

resource "aws_api_gateway_resource" "session" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.root["sessions"].id
  path_part   = "{sessionId}"
}

resource "aws_api_gateway_resource" "session_action" {
  for_each = local.session_actions

  rest_api_id = aws_api_gateway_rest_api.this.id
  parent_id   = aws_api_gateway_resource.session.id
  path_part   = each.key
}

resource "aws_api_gateway_request_validator" "parameters" {
  name                        = "${local.name}-validate-parameters"
  rest_api_id                 = aws_api_gateway_rest_api.this.id
  validate_request_body       = false
  validate_request_parameters = true
}

resource "aws_api_gateway_method" "post" {
  for_each = local.post_routes

  rest_api_id   = aws_api_gateway_rest_api.this.id
  resource_id   = each.value
  http_method   = "POST"
  authorization = "CUSTOM"
  authorizer_id = aws_api_gateway_authorizer.tenant.id

  api_key_required     = true # habilita el throttling por usage plan de tenant
  request_validator_id = aws_api_gateway_request_validator.parameters.id

  request_parameters = contains(local.session_actions, each.key) ? {
    "method.request.path.sessionId" = true
  } : {}
}

resource "aws_api_gateway_integration" "post" {
  for_each = local.post_routes

  rest_api_id = aws_api_gateway_rest_api.this.id
  resource_id = each.value
  http_method = aws_api_gateway_method.post[each.key].http_method

  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = var.api_function_invoke_arn
}

# Sonda de salud: sin autorizador ni clave. El manejador responde sin tocar dependencias.
resource "aws_api_gateway_method" "health" {
  # checkov:skip=CKV_AWS_59:Sonda de salud publica a proposito; no lee ni escribe datos.
  # checkov:skip=CKV2_AWS_70:La misma razon: no lleva autorizador ni clave de API.
  rest_api_id          = aws_api_gateway_rest_api.this.id
  resource_id          = aws_api_gateway_resource.root["healthz"].id
  http_method          = "GET"
  authorization        = "NONE"
  request_validator_id = aws_api_gateway_request_validator.parameters.id
}

resource "aws_api_gateway_integration" "health" {
  rest_api_id = aws_api_gateway_rest_api.this.id
  resource_id = aws_api_gateway_resource.root["healthz"].id
  http_method = aws_api_gateway_method.health.http_method

  type                    = "AWS_PROXY"
  integration_http_method = "POST"
  uri                     = var.api_function_invoke_arn
}

resource "aws_lambda_permission" "api" {
  statement_id  = "AllowApiGatewayInvokeApiFunction"
  action        = "lambda:InvokeFunction"
  function_name = var.api_function_arn
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.this.execution_arn}/*/*"
}

# ---------------------------------------------------------------------------
# Despliegue y etapa
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "access" {
  # checkov:skip=CKV_AWS_338:Guarda la IP de origen, dato personal: 90 dias como maximo (docs/12 §2; decision del titular del 01/01/2027).
  name              = "/aws/apigateway/${local.name}-api/access"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.log_kms_key_arn

  tags = var.tags
}

resource "aws_api_gateway_deployment" "this" {
  rest_api_id = aws_api_gateway_rest_api.this.id

  # Fuerza un despliegue nuevo cuando cambia cualquier pieza de la definicion.
  triggers = {
    redeployment = sha1(jsonencode([
      local.post_routes,
      aws_api_gateway_method.post,
      aws_api_gateway_integration.post,
      aws_api_gateway_method.health,
      aws_api_gateway_integration.health,
      aws_api_gateway_authorizer.tenant,
    ]))
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_api_gateway_stage" "this" {
  # checkov:skip=CKV_AWS_120:La cache guardaria respuestas con datos personales; el unico GET es la sonda de salud, que no la necesita.
  # checkov:skip=CKV2_AWS_77:La regla exige AWSManagedRulesAnonymousIpList, que bloquea rangos de proveedores de nube, posible origen de los comercios.
  # checkov:skip=CKV2_AWS_51:El certificado de cliente autentica ante un servidor de destino; aqui el destino es Lambda (AWS_PROXY).
  rest_api_id   = aws_api_gateway_rest_api.this.id
  deployment_id = aws_api_gateway_deployment.this.id
  stage_name    = var.stage_name

  xray_tracing_enabled = var.enable_xray

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.access.arn

    # El tenant se registra en cada peticion: la tenancy debe ser observable en
    # todo log, metrica y traza de auditoria.
    format = jsonencode({
      requestId          = "$context.requestId"
      tenantId           = "$context.authorizer.tenant_id"
      ip                 = "$context.identity.sourceIp"
      requestTime        = "$context.requestTime"
      httpMethod         = "$context.httpMethod"
      resourcePath       = "$context.resourcePath"
      status             = "$context.status"
      protocol           = "$context.protocol"
      responseLength     = "$context.responseLength"
      integrationLatency = "$context.integrationLatency"
      apiKeyId           = "$context.identity.apiKeyId"
    })
  }

  tags = var.tags
}

resource "aws_api_gateway_method_settings" "all" {
  # checkov:skip=CKV_AWS_225:La cache guardaria respuestas con datos personales; las rutas de negocio no se almacenan.
  rest_api_id = aws_api_gateway_rest_api.this.id
  stage_name  = aws_api_gateway_stage.this.stage_name
  method_path = "*/*"

  settings {
    metrics_enabled        = true
    logging_level          = var.execution_log_level
    data_trace_enabled     = false # volcaria cuerpos con PII a CloudWatch
    throttling_rate_limit  = var.stage_throttle_rate_limit
    throttling_burst_limit = var.stage_throttle_burst_limit
  }
}

# ---------------------------------------------------------------------------
# Planes de uso por tenant
#
# Un plan por tenant permite cuotas y throttling diferenciados por tier y evita
# que un tenant ruidoso consuma la capacidad de los demas.
# ---------------------------------------------------------------------------

resource "aws_api_gateway_api_key" "tenant" {
  for_each = var.tenant_usage_plans

  name        = "${local.name}-key-${each.key}"
  description = "Clave de API del tenant ${each.key}."
  enabled     = true

  tags = merge(var.tags, { "tenant-id" = each.key })
}

resource "aws_api_gateway_usage_plan" "tenant" {
  for_each = var.tenant_usage_plans

  name        = "${local.name}-plan-${each.key}"
  description = "Plan de uso del tenant ${each.key} (tier ${each.value.tier})."

  api_stages {
    api_id = aws_api_gateway_rest_api.this.id
    stage  = aws_api_gateway_stage.this.stage_name
  }

  throttle_settings {
    rate_limit  = each.value.rate_limit
    burst_limit = each.value.burst_limit
  }

  dynamic "quota_settings" {
    for_each = each.value.quota_limit == null ? [] : [1]
    content {
      limit  = each.value.quota_limit
      period = each.value.quota_period
    }
  }

  tags = merge(var.tags, { "tenant-id" = each.key })
}

resource "aws_api_gateway_usage_plan_key" "tenant" {
  for_each = var.tenant_usage_plans

  key_id        = aws_api_gateway_api_key.tenant[each.key].id
  key_type      = "API_KEY"
  usage_plan_id = aws_api_gateway_usage_plan.tenant[each.key].id
}

# ---------------------------------------------------------------------------
# WAF opcional
# ---------------------------------------------------------------------------

resource "aws_wafv2_web_acl" "this" {
  # checkov:skip=CKV2_AWS_31:Registro pagado; decision del titular del 01/01/2027: activar antes de usar datos reales.
  count = var.enable_waf ? 1 : 0

  name        = "${local.name}-api-waf"
  description = "Proteccion perimetral de la API de onboarding."
  scope       = "REGIONAL"

  default_action {
    allow {}
  }

  rule {
    name     = "AWSManagedRulesCommonRuleSet"
    priority = 1

    override_action {
      none {}
    }

    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesCommonRuleSet"
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "CommonRuleSet"
      sampled_requests_enabled   = false # evita capturar cuerpos con PII
    }
  }

  rule {
    name     = "AWSManagedRulesKnownBadInputsRuleSet"
    priority = 3

    override_action {
      none {}
    }

    statement {
      managed_rule_group_statement {
        vendor_name = "AWS"
        name        = "AWSManagedRulesKnownBadInputsRuleSet"
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "KnownBadInputs"
      sampled_requests_enabled   = false # evita capturar cuerpos con PII
    }
  }

  rule {
    name     = "RateLimitPerIp"
    priority = 2

    action {
      block {}
    }

    statement {
      rate_based_statement {
        limit              = var.waf_rate_limit
        aggregate_key_type = "IP"
      }
    }

    visibility_config {
      cloudwatch_metrics_enabled = true
      metric_name                = "RateLimitPerIp"
      sampled_requests_enabled   = false
    }
  }

  visibility_config {
    cloudwatch_metrics_enabled = true
    metric_name                = "${local.name}-api-waf"
    sampled_requests_enabled   = false
  }

  tags = var.tags
}

resource "aws_wafv2_web_acl_association" "this" {
  count = var.enable_waf ? 1 : 0

  resource_arn = aws_api_gateway_stage.this.arn
  web_acl_arn  = aws_wafv2_web_acl.this[0].arn
}
