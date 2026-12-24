# ---------------------------------------------------------------------------
# Computo serverless: funciones Lambda en dos formatos.
#
#   - zip      : logica de negocio ligera (resolucion de plan, scoring,
#                despacho de revision, purga). Arranque rapido, artefacto
#                pequeno.
#   - contenedor: inferencia (ONNX de calidad de imagen, embeddings faciales,
#                preprocesado con OpenCV). Imagen de hasta 10 GB
#                descomprimida.
#
# DIMENSIONADO DE MEMORIA
# -----------------------
# El rango real de Lambda es 128 MB - 10.240 MB en incrementos de 1 MB. No
# existe ningun requisito de memoria ligado a extensiones vectoriales: la
# documentacion de Lambda cubre AVX2 y arm64 usa NEON. `inference_memory_mb`
# tiene un valor por defecto razonable, NO un valor recomendado: en Lambda la
# vCPU asignada es proporcional a la memoria, asi que el punto optimo de
# coste-latencia solo se encuentra PERFILANDO la funcion real con su modelo
# real. Empiece por el valor por defecto, mida, y ajuste.
# ---------------------------------------------------------------------------

data "aws_region" "current" {}
data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  name      = "og-${var.env}"
  partition = data.aws_partition.current.partition

  # Variables de entorno comunes a todas las funciones. El limite agregado de
  # variables de entorno es 4 KB: no meta aqui configuracion voluminosa.
  #
  # Solo se pasan variables que el codigo lee (`config.py`, prefijo OG_). Los
  # nombres de tabla no se pasan: el codigo los arma con `og-{env}-{componente}`,
  # que es el mismo patron con el que Terraform nombra las tablas.
  common_environment = merge(
    {
      OG_ENVIRONMENT    = var.env
      OG_CLOUD_PROVIDER = "aws"
      OG_REGION         = data.aws_region.current.region
      OG_LOG_LEVEL      = var.log_level
      OG_SERVICE_NAME   = "onboarding-generico"
      # Deposito de documentos de identidad. El nombre OG_ARTIFACT_BUCKET es el que lee el codigo.
      OG_ARTIFACT_BUCKET = var.documents_bucket_name
      # Deposito de selfies y foto de referencia. Lo lee el adaptador de almacenamiento
      # (si falta, usa el de artefactos).
      OG_BIOMETRICS_BUCKET = var.biometrics_bucket_name
      # La lee el codigo (Settings): con el prefijo OG_ y el ARN, no el alias. La politica de los
      # buckets compara este ARN en cada escritura y Rekognition cifra con esta misma clave.
      OG_STORAGE_KMS_KEY_ARN = var.platform_kms_key_arn
    },
    var.extra_environment,
  )

  # Variables propias de cada funcion: cada una recibe solo las que su manejador lee. El
  # disparador de Cognito no aparece: sus variables no pueden depender de la identidad.
  function_environment = {
    "authorizer" = {
      OG_COGNITO_USER_POOL_ID       = var.cognito_user_pool_id
      OG_COGNITO_ALLOWED_CLIENT_IDS = join(",", var.cognito_allowed_client_ids)
    }
    "api" = merge(
      {
        OG_SPECS_BUCKET          = var.specs_bucket_name
        OG_EVENT_BUS_NAME        = var.event_bus_name
        OG_DEDICATED_KEY_TENANTS = join(",", sort(keys(var.dedicated_tenant_key_arns)))
        # Solo la API lee documentos: los trabajos no dependen del modelo.
        OG_BEDROCK_MODEL_ID = var.bedrock_model_id
      },
      var.enable_saga ? { OG_STATE_MACHINE_ARN = var.state_machine_arn } : {},
    )
    "expire-sessions" = {
      OG_TENANT_IDS = join(",", sort(var.tenant_ids))
    }
    "gdpr-purge" = {
      OG_TENANT_IDS            = join(",", sort(var.tenant_ids))
      OG_DEDICATED_KEY_TENANTS = join(",", sort(keys(var.dedicated_tenant_key_arns)))
    }
  }

  # Funciones que invoca el proveedor de identidad. Van en un recurso aparte: el user pool
  # necesita su ARN y las demas funciones necesitan el identificador del user pool.
  identity_trigger_keys = ["pre-token-generation"]

  function_keys = toset(concat(keys(var.zip_functions), keys(var.container_functions)))

  # Manejadores que miden la calidad de la foto del documento (`SubmitDocument`, OpenCV): sus
  # funciones usan el zip con vision. `tests/unit/test_terraform_wiring.py` compara la lista
  # con la que sale del codigo.
  vision_handlers = ["api_sessions"]
  vision_functions = toset([
    for name, function in var.zip_functions : name
    if contains(local.vision_handlers, reverse(split(".", function.handler))[0])
  ])

  # Un identificador con prefijo geografico es un perfil de inferencia; sin el, un modelo.
  bedrock_geo_prefix   = "^(us-gov|us|eu|apac|jp|au|ca|in)[.]"
  bedrock_uses_profile = can(regex(local.bedrock_geo_prefix, var.bedrock_model_id))
  bedrock_base_model_id = (local.bedrock_uses_profile
    ? replace(var.bedrock_model_id, "/${local.bedrock_geo_prefix}/", "")
  : var.bedrock_model_id)
  bedrock_source_model_arn = "arn:${local.partition}:bedrock:${data.aws_region.current.region}::foundation-model/${local.bedrock_base_model_id}"

  # Del perfil: su ARN y el del modelo en la region de origen y en cada region de destino.
  bedrock_profile_arn = one(data.aws_bedrock_inference_profile.extraction[*].inference_profile_arn)
  bedrock_profile_model_arns = distinct(concat(
    [local.bedrock_source_model_arn],
    flatten([for profile in data.aws_bedrock_inference_profile.extraction : profile.models[*].model_arn]),
  ))

  tenant_object_arns = [
    "${var.documents_bucket_arn}/tenants/*",
    "${var.biometrics_bucket_arn}/tenants/*",
  ]
}

# ---------------------------------------------------------------------------
# Repositorios ECR para las funciones basadas en imagen
# ---------------------------------------------------------------------------

resource "aws_ecr_repository" "this" {
  for_each = var.container_functions

  name                 = "${local.name}/${each.key}"
  image_tag_mutability = "IMMUTABLE" # un tag nunca cambia de digest: reproducibilidad

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "KMS"
    kms_key         = var.platform_kms_key_arn
  }

  tags = var.tags
}

resource "aws_ecr_lifecycle_policy" "this" {
  for_each = aws_ecr_repository.this

  repository = each.value.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Conservar solo las ultimas imagenes etiquetadas para release"
        selection = {
          tagStatus     = "tagged"
          tagPrefixList = ["v"]
          countType     = "imageCountMoreThan"
          countNumber   = var.ecr_retained_image_count
        }
        action = { type = "expire" }
      },
      {
        rulePriority = 2
        description  = "Purgar imagenes sin etiqueta a los 7 dias"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 7
        }
        action = { type = "expire" }
      },
    ]
  })
}

# ---------------------------------------------------------------------------
# Firma de codigo (ADR-0018)
#
# Solo aplica a las funciones zip y a su capa. Las funciones con imagen de
# contenedor no admiten firma de codigo y quedan con una excepcion escrita.
# ---------------------------------------------------------------------------

resource "aws_signer_signing_profile" "lambda" {
  platform_id = "AWSLambda-SHA384-ECDSA"
  name_prefix = "og_${var.env}_lambda_"

  tags = var.tags
}

resource "aws_lambda_code_signing_config" "this" {
  description = "Firma de codigo de las funciones zip de ${local.name}."

  allowed_publishers {
    signing_profile_version_arns = [aws_signer_signing_profile.lambda.version_arn]
  }

  policies {
    untrusted_artifact_on_deployment = var.code_signing_policy
  }

  tags = var.tags
}

# ---------------------------------------------------------------------------
# Capa compartida (solo para funciones zip)
# ---------------------------------------------------------------------------

resource "aws_lambda_layer_version" "shared" {
  count = var.shared_layer_s3_key == null ? 0 : 1

  layer_name          = "${local.name}-shared"
  description         = "Nucleo hexagonal compartido: dominio, puertos y utilidades de cifrado de sobre."
  s3_bucket           = var.artifacts_bucket_name
  s3_key              = var.shared_layer_s3_key
  compatible_runtimes = [var.python_runtime]

  compatible_architectures = [var.zip_architecture]
}

# ---------------------------------------------------------------------------
# Un rol de ejecucion por funcion, con solo lo que su manejador llama
#
# Los permisos salen de `handlers/aws/lambda_handlers.py` y `adapters/aws/*.py`. Los
# permisos de borrado de la funcion de purga los adjunta el modulo `aws/gdpr`.
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  for_each = local.function_keys

  name               = "${local.name}-${each.key}-execution"
  description        = "Rol de ejecucion de la funcion ${local.name}-${each.key}."
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
  tags               = var.tags
}

resource "aws_iam_role_policy_attachment" "basic" {
  for_each = aws_iam_role.execution

  role       = each.value.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "vpc" {
  for_each = var.vpc_config == null ? toset([]) : local.function_keys

  role       = aws_iam_role.execution[each.key].name
  policy_arn = "arn:${local.partition}:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

resource "aws_iam_role_policy_attachment" "xray" {
  for_each = aws_iam_role.execution

  role       = each.value.name
  policy_arn = "arn:${local.partition}:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# Comun a todas: las tablas y las variables de entorno van cifradas con la clave de plataforma,
# y ninguna escribe las particiones de plataforma.
data "aws_iam_policy_document" "base" {
  source_policy_documents = [data.aws_iam_policy_document.deny_platform_writes.json]

  statement {
    sid       = "PlatformKeyDecrypt"
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = [var.platform_kms_key_arn]
  }
}

# Ninguna funcion es de operacion de plataforma: ninguna escribe la configuracion de plataforma
# (de ahi sale el inquilino de cada cliente) ni las especificaciones publicadas. La autorizacion de
# `TransactWriteItems` es la de `PutItem`, `UpdateItem` y `DeleteItem`, asi que tambien queda
# cubierta.
data "aws_iam_policy_document" "deny_platform_writes" {
  statement {
    sid    = "DenyPlatformPartitionWrites"
    effect = "Deny"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
    ]
    resources = [var.core_table_arn]

    condition {
      test     = "ForAnyValue:StringLike"
      variable = "dynamodb:LeadingKeys"
      values   = ["PLATFORM#*", "SPEC#*"]
    }
  }
}

# `pre_token_generation`: lee el mapa cliente->inquilino de la configuracion de plataforma.
data "aws_iam_policy_document" "pre_token_generation" {
  source_policy_documents = [data.aws_iam_policy_document.base.json]

  statement {
    sid       = "ReadClientTenantMap"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem"]
    resources = [var.core_table_arn]

    condition {
      test     = "ForAllValues:StringEquals"
      variable = "dynamodb:LeadingKeys"
      values   = ["PLATFORM#CONFIG"]
    }
  }
}

# `lambda_authorizer`: lee la concesion del principal.
data "aws_iam_policy_document" "authorizer" {
  source_policy_documents = [data.aws_iam_policy_document.base.json]

  statement {
    sid       = "ReadGrants"
    effect    = "Allow"
    actions   = ["dynamodb:GetItem"]
    resources = [var.core_table_arn]
  }
}

# `gdpr_purge`: cerrojo de la purga y escritura en la cola de fallos (cifrada). El resto, en
# el modulo `aws/gdpr`.
data "aws_iam_policy_document" "gdpr_purge" {
  source_policy_documents = [data.aws_iam_policy_document.base.json]

  statement {
    sid       = "PurgeLock"
    effect    = "Allow"
    actions   = ["dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [var.locks_table_arn]
  }

  statement {
    sid       = "PlatformKeyForFailureQueue"
    effect    = "Allow"
    actions   = ["kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [var.platform_kms_key_arn]
  }
}

# `expire_sessions`: comprueba la concesion, lee las sesiones por estado y su auditoria, y
# escribe la sesion vencida y su evento en una transaccion. Ademas guarda los cursores de los
# recorridos de tramites trabados y de altas por vencer. No toca objetos ni claves.
data "aws_iam_policy_document" "expire_sessions" {
  source_policy_documents = [data.aws_iam_policy_document.base.json]

  statement {
    sid    = "ExpireSessions"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:Query",
      "dynamodb:PutItem",
      # Guardar los cursores de los recorridos de trabadas y de altas por vencer.
      "dynamodb:UpdateItem",
    ]
    resources = [
      var.core_table_arn,
      "${var.core_table_arn}/index/*",
    ]
  }
}

# `api_sessions`: sesiones, artefactos, prueba de vida, decision y revision humana.
data "aws_iam_policy_document" "api" {
  source_policy_documents = [data.aws_iam_policy_document.base.json]

  statement {
    sid    = "CoreTableAccess"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem", # descarta el caso de revision que quedo huerfano
      "dynamodb:Query",
    ]
    resources = [
      var.core_table_arn,
      "${var.core_table_arn}/index/*",
    ]
  }

  statement {
    sid       = "PlatformCatalogRead"
    effect    = "Allow"
    actions   = ["dynamodb:Query"]
    resources = [var.capabilities_table_arn]
  }

  # Claves por inquilino (ADR-0019): leer y crear la primera version. Nunca borrar.
  statement {
    sid    = "TenantBranchKeys"
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:Query",
      "dynamodb:PutItem",
      "dynamodb:ConditionCheckItem",
    ]
    resources = [var.keystore_table_arn]
  }

  statement {
    sid       = "PlatformKeyUsage"
    effect    = "Allow"
    actions   = ["kms:GenerateDataKey", "kms:DescribeKey"]
    resources = [var.platform_kms_key_arn]
  }

  # Cada CMK dedicada solo sirve para su inquilino: el contexto de cifrado debe nombrarlo.
  dynamic "statement" {
    for_each = var.dedicated_tenant_key_arns
    content {
      effect    = "Allow"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
      resources = [statement.value]

      condition {
        test     = "StringEquals"
        variable = "kms:EncryptionContext:tenant"
        values   = [statement.key]
      }
    }
  }

  dynamic "statement" {
    for_each = length(var.dedicated_tenant_key_arns) > 0 ? [1] : []
    content {
      sid       = "DescribeDedicatedKeys"
      effect    = "Allow"
      actions   = ["kms:DescribeKey"]
      resources = values(var.dedicated_tenant_key_arns)
    }
  }

  # Depositos de documentos y de biometria. El codigo escribe bajo `tenants/<tenant>/`.
  # La comparacion facial fija la version que lee (`s3:GetObjectVersion`) y el descarte de
  # una captura borra todas sus versiones.
  statement {
    sid    = "TenantObjects"
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:PutObject",
      "s3:DeleteObjectVersion",
    ]
    resources = local.tenant_object_arns
  }

  statement {
    sid    = "TenantObjectListing"
    effect = "Allow"
    actions = [
      "s3:ListBucket",
      "s3:ListBucketVersions",
    ]
    resources = [
      var.documents_bucket_arn,
      var.biometrics_bucket_arn,
    ]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["tenants/*"]
    }
  }

  # Toda escritura en los dos depositos debe llevar la clave de plataforma. La politica del
  # bucket ya lo exige; esta negacion lo repite en el rol para que el error sea del lado del
  # llamador. Sin la cabecera, `StringNotEquals` se cumple y la peticion se niega.
  statement {
    sid     = "DenyPutWithoutPlatformKey"
    effect  = "Deny"
    actions = ["s3:PutObject"]
    resources = [
      "${var.documents_bucket_arn}/*",
      "${var.biometrics_bucket_arn}/*",
    ]

    condition {
      test     = "StringNotEquals"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values   = [var.platform_kms_key_arn]
    }
  }

  # Especificaciones publicadas: la API solo las lee. Publicar es del aprovisionamiento.
  statement {
    sid       = "ReadFlowSpecs"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${var.specs_bucket_arn}/*"]
  }

  statement {
    sid       = "ListFlowSpecs"
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = [var.specs_bucket_arn]
  }

  statement {
    sid       = "PublishIntegrationEvents"
    effect    = "Allow"
    actions   = ["events:PutEvents"]
    resources = [var.event_bus_arn]
  }

  # Textract, la comparacion facial y la prueba de vida (ADR-0017) no admiten ARN de
  # recurso: "*" es lo unico valido.
  statement {
    sid    = "DocumentAndFaceAnalysis"
    effect = "Allow"
    actions = [
      "textract:DetectDocumentText",
      "rekognition:CompareFaces",
      "rekognition:CreateFaceLivenessSession",
      "rekognition:GetFaceLivenessSessionResults",
    ]
    resources = ["*"]
  }

  # Solo el modelo configurado. Con un perfil geografico hacen falta el perfil y el modelo en
  # cada region a la que puede enrutar, este ultimo solo a traves de ese perfil:
  # https://docs.aws.amazon.com/bedrock/latest/userguide/geographic-cross-region-inference.html
  dynamic "statement" {
    for_each = var.bedrock_model_id != "" && !local.bedrock_uses_profile ? [1] : []
    content {
      sid       = "InvokeExtractionModel"
      effect    = "Allow"
      actions   = ["bedrock:InvokeModel"]
      resources = [local.bedrock_source_model_arn]
    }
  }

  dynamic "statement" {
    for_each = local.bedrock_uses_profile ? [1] : []
    content {
      sid       = "InvokeExtractionProfile"
      effect    = "Allow"
      actions   = ["bedrock:InvokeModel"]
      resources = [local.bedrock_profile_arn]
    }
  }

  dynamic "statement" {
    for_each = local.bedrock_uses_profile ? [1] : []
    content {
      sid       = "InvokeModelThroughProfile"
      effect    = "Allow"
      actions   = ["bedrock:InvokeModel"]
      resources = local.bedrock_profile_model_arns

      condition {
        test     = "StringEquals"
        variable = "bedrock:InferenceProfileArn"
        values   = [local.bedrock_profile_arn]
      }
    }
  }
}

# Regiones de destino del perfil, tal como las publica Bedrock.
data "aws_bedrock_inference_profile" "extraction" {
  count = local.bedrock_uses_profile ? 1 : 0

  inference_profile_id = var.bedrock_model_id
}

locals {
  function_policies = {
    "pre-token-generation" = data.aws_iam_policy_document.pre_token_generation.json
    "authorizer"           = data.aws_iam_policy_document.authorizer.json
    "api"                  = data.aws_iam_policy_document.api.json
    "gdpr-purge"           = data.aws_iam_policy_document.gdpr_purge.json
    "expire-sessions"      = data.aws_iam_policy_document.expire_sessions.json
  }
}

# Una funcion que no figura en el mapa (p. ej. las de la saga) solo recibe lo comun.
resource "aws_iam_role_policy" "execution" {
  for_each = aws_iam_role.execution

  name   = "${each.value.name}-policy"
  role   = each.value.id
  policy = lookup(local.function_policies, each.key, data.aws_iam_policy_document.base.json)
}

# ---------------------------------------------------------------------------
# Log groups: se crean explicitamente para controlar retencion y cifrado.
# Si se deja que Lambda los cree, quedan con retencion indefinida.
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "functions" {
  for_each = merge(var.zip_functions, var.container_functions)

  name              = "/aws/lambda/${local.name}-${each.key}"
  retention_in_days = var.log_retention_days
  kms_key_id        = var.log_kms_key_arn

  tags = var.tags
}

# ---------------------------------------------------------------------------
# Funciones empaquetadas como zip
# ---------------------------------------------------------------------------

resource "aws_lambda_function" "zip" {
  # checkov:skip=CKV_AWS_116:Sin cola de fallos a proposito. `authorizer` y `api` se invocan de
  # forma sincrona; `gdpr-purge` recibe el stream (con destino de fallos en `aws/gdpr`) y un
  # barrido; `expire-sessions` es asincrona, pero su evento es fijo y sin datos: la corrida
  # siguiente rehace el trabajo y el fallo lo avisa la alarma de errores de la funcion.
  for_each = { for k, v in var.zip_functions : k => v if !contains(local.identity_trigger_keys, k) }

  function_name = "${local.name}-${each.key}"
  description   = each.value.description
  role          = aws_iam_role.execution[each.key].arn

  s3_bucket = var.artifacts_bucket_name
  s3_key    = contains(local.vision_functions, each.key) ? var.vision_zip_s3_key : each.value.s3_key

  # El objeto de s3_key debe ser el artefacto FIRMADO por el perfil de este
  # entorno; con `Enforce`, un zip sin firma valida se rechaza al desplegar.
  code_signing_config_arn = aws_lambda_code_signing_config.this.arn

  handler       = each.value.handler
  runtime       = var.python_runtime
  architectures = [var.zip_architecture]

  # Publicar version es requisito de los alias y de la concurrencia
  # aprovisionada: no se puede fijar sobre $LATEST.
  publish = true

  memory_size = each.value.memory_mb
  timeout     = each.value.timeout_seconds

  # Concurrencia reservada: acota el gasto de una funcion y, mas importante,
  # impide que un pico en un paso agote la concurrencia de toda la cuenta.
  # -1 significa sin reserva.
  reserved_concurrent_executions = each.value.reserved_concurrency

  layers = var.shared_layer_s3_key == null ? [] : [aws_lambda_layer_version.shared[0].arn]

  environment {
    variables = merge(
      local.common_environment,
      try(local.function_environment[each.key], {}),
      each.value.environment,
    )
  }

  dynamic "vpc_config" {
    for_each = each.value.in_vpc && var.vpc_config != null ? [var.vpc_config] : []
    content {
      subnet_ids         = vpc_config.value.subnet_ids
      security_group_ids = vpc_config.value.security_group_ids
    }
  }

  tracing_config {
    mode = var.enable_xray ? "Active" : "PassThrough"
  }

  kms_key_arn = var.platform_kms_key_arn

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.functions, aws_iam_role_policy.execution]

  lifecycle {
    precondition {
      condition     = each.key != "api" || var.bedrock_model_id != ""
      error_message = "bedrock_model_id (aws_bedrock_model_id) es obligatorio para la funcion api, que lee documentos."
    }
    precondition {
      condition = (contains(local.vision_functions, each.key)
        ? var.vision_zip_s3_key != null && each.value.s3_key == null
      : each.value.s3_key != null)
      error_message = "Las funciones con vision toman su artefacto de vision_zip_s3_key y no declaran s3_key; las demas exigen s3_key."
    }

    precondition {
      condition     = contains(local.vision_functions, each.key) || each.value.s3_key != var.vision_zip_s3_key
      error_message = "s3_key (zip base) y vision_zip_s3_key deben ser claves distintas."
    }
  }
}

# ---------------------------------------------------------------------------
# Disparadores de identidad (zip, mismos controles que las demas funciones)
#
# Recurso aparte para evitar un ciclo: el user pool necesita este ARN. Sus variables no
# pueden salir del modulo de identidad.
# ---------------------------------------------------------------------------

resource "aws_lambda_function" "identity_trigger" {
  # checkov:skip=CKV_AWS_116:Cognito invoca el disparador de forma sincrona;
  # `dead_letter_config` solo actua en invocaciones asincronas.
  for_each = { for k, v in var.zip_functions : k => v if contains(local.identity_trigger_keys, k) }

  function_name = "${local.name}-${each.key}"
  description   = each.value.description
  role          = aws_iam_role.execution[each.key].arn

  s3_bucket = var.artifacts_bucket_name
  s3_key    = each.value.s3_key

  # El objeto de s3_key debe ser el artefacto FIRMADO por el perfil de este
  # entorno; con `Enforce`, un zip sin firma valida se rechaza al desplegar.
  code_signing_config_arn = aws_lambda_code_signing_config.this.arn

  handler       = each.value.handler
  runtime       = var.python_runtime
  architectures = [var.zip_architecture]

  # Publicar version es requisito de los alias y de la concurrencia
  # aprovisionada: no se puede fijar sobre $LATEST.
  publish = true

  memory_size = each.value.memory_mb
  timeout     = each.value.timeout_seconds

  # Concurrencia reservada: acota el gasto de una funcion y, mas importante,
  # impide que un pico en un paso agote la concurrencia de toda la cuenta.
  # -1 significa sin reserva.
  reserved_concurrent_executions = each.value.reserved_concurrency

  layers = var.shared_layer_s3_key == null ? [] : [aws_lambda_layer_version.shared[0].arn]

  environment {
    variables = merge(local.common_environment, each.value.environment)
  }

  dynamic "vpc_config" {
    for_each = each.value.in_vpc && var.vpc_config != null ? [var.vpc_config] : []
    content {
      subnet_ids         = vpc_config.value.subnet_ids
      security_group_ids = vpc_config.value.security_group_ids
    }
  }

  tracing_config {
    mode = var.enable_xray ? "Active" : "PassThrough"
  }

  kms_key_arn = var.platform_kms_key_arn

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.functions, aws_iam_role_policy.execution]

  lifecycle {
    precondition {
      condition     = each.value.s3_key != null
      error_message = "Los disparadores de identidad exigen s3_key."
    }

    precondition {
      condition     = each.value.s3_key != var.vision_zip_s3_key
      error_message = "s3_key (zip base) y vision_zip_s3_key deben ser claves distintas."
    }
  }
}

# ---------------------------------------------------------------------------
# Funciones empaquetadas como imagen de contenedor
# ---------------------------------------------------------------------------

resource "aws_lambda_function" "container" {
  # checkov:skip=CKV_AWS_116:Estas funciones se invocan de forma sincrona, desde la
  # integracion de API Gateway y desde `arn:aws:states:::lambda:invoke`.
  # `dead_letter_config` solo actua en invocaciones asincronas, asi que la cola
  # nunca recibiria nada; los fallos los maneja el `Catch` de la maquina de estados.
  # checkov:skip=CKV_AWS_272:Lambda no admite firma de codigo en funciones con imagen
  # de contenedor (la API responde 400 si se asocia una configuracion). La
  # compensacion esta en el ADR-0018.
  for_each = var.container_functions

  function_name = "${local.name}-${each.key}"
  description   = each.value.description
  role          = aws_iam_role.execution[each.key].arn

  package_type = "Image"
  image_uri    = "${aws_ecr_repository.this[each.key].repository_url}:${each.value.image_tag}"

  # x86_64 explicito cuando la inferencia depende de AVX2. arm64 usa NEON y
  # suele salir mas barato, pero exige recompilar las dependencias nativas.
  architectures = [each.value.architecture]

  publish = true

  # Valor de partida, no recomendacion: perfile la funcion real. La vCPU
  # asignada es proporcional a la memoria.
  memory_size = coalesce(each.value.memory_mb, var.inference_memory_mb)
  timeout     = each.value.timeout_seconds

  reserved_concurrent_executions = each.value.reserved_concurrency

  # /tmp es disco real en Lambda, no tmpfs: no descuenta de la memoria.
  ephemeral_storage {
    size = each.value.ephemeral_storage_mb
  }

  environment {
    variables = merge(local.common_environment, each.value.environment)
  }

  dynamic "vpc_config" {
    for_each = each.value.in_vpc && var.vpc_config != null ? [var.vpc_config] : []
    content {
      subnet_ids         = vpc_config.value.subnet_ids
      security_group_ids = vpc_config.value.security_group_ids
    }
  }

  tracing_config {
    mode = var.enable_xray ? "Active" : "PassThrough"
  }

  kms_key_arn = var.platform_kms_key_arn

  tags = var.tags

  depends_on = [aws_cloudwatch_log_group.functions, aws_iam_role_policy.execution]
}

# ---------------------------------------------------------------------------
# Alias y concurrencia aprovisionada
#
# La concurrencia aprovisionada solo puede fijarse sobre un alias o una version
# publicada, nunca sobre $LATEST. Se factura de forma continua, este o no
# atendiendo peticiones: en dev suele valer cero.
# ---------------------------------------------------------------------------

resource "aws_lambda_alias" "live" {
  for_each = merge(
    { for k, v in var.zip_functions : k => v if v.provisioned_concurrency > 0 },
    { for k, v in var.container_functions : k => v if v.provisioned_concurrency > 0 },
  )

  name = "live"
  function_name = try(
    aws_lambda_function.zip[each.key].function_name,
    aws_lambda_function.identity_trigger[each.key].function_name,
    aws_lambda_function.container[each.key].function_name,
  )
  function_version = try(
    aws_lambda_function.zip[each.key].version,
    aws_lambda_function.identity_trigger[each.key].version,
    aws_lambda_function.container[each.key].version,
  )
}

resource "aws_lambda_provisioned_concurrency_config" "live" {
  for_each = aws_lambda_alias.live

  function_name = each.value.function_name
  qualifier     = each.value.name
  provisioned_concurrent_executions = try(
    var.zip_functions[each.key].provisioned_concurrency,
    var.container_functions[each.key].provisioned_concurrency,
  )
}

# ---------------------------------------------------------------------------
# Barrido de vencimiento programado
#
# Vence las altas sin decidir cuya fecha ya paso; sin el, un alta abandonada no se purgaria
# nunca. Solo existe si la funcion `expire-sessions` se declara.
# ---------------------------------------------------------------------------

locals {
  expiry_functions = toset([for k in keys(var.zip_functions) : k if k == "expire-sessions"])
}

resource "aws_cloudwatch_event_rule" "expiry_sweep" {
  for_each = local.expiry_functions

  name                = "${local.name}-expiry-sweep"
  description         = "Vence las sesiones sin decidir cuyo plazo ya paso."
  schedule_expression = var.expiry_schedule_expression
  state               = "ENABLED"
  tags                = var.tags
}

resource "aws_cloudwatch_event_target" "expiry_sweep" {
  for_each = local.expiry_functions

  rule  = aws_cloudwatch_event_rule.expiry_sweep[each.key].name
  arn   = aws_lambda_function.zip[each.key].arn
  input = jsonencode({ mode = "EXPIRY_SWEEP" })
}

resource "aws_lambda_permission" "expiry_sweep" {
  for_each = local.expiry_functions

  statement_id  = "AllowScheduledExpirySweep"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.zip[each.key].function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.expiry_sweep[each.key].arn
}
