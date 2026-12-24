variable "env" {
  description = "Identificador del entorno (dev, stg, prd)."
  type        = string
}

variable "python_runtime" {
  description = "Runtime gestionado de las funciones empaquetadas como zip."
  type        = string
  default     = "python3.14"
}

variable "zip_architecture" {
  description = "Arquitectura de las funciones zip: x86_64 o arm64. arm64 es mas barato pero exige dependencias nativas compiladas para esa arquitectura."
  type        = string
  default     = "arm64"
}

variable "inference_memory_mb" {
  description = "Memoria por defecto de las funciones de inferencia, en MB. Valor de PARTIDA, no recomendacion: el rango real de Lambda es 128 a 10240 MB y la vCPU asignada es proporcional a la memoria, asi que el optimo de coste y latencia solo se encuentra perfilando la funcion con su modelo real. No existe ningun requisito de memoria ligado a extensiones vectoriales."
  type        = number
  default     = 4096

  validation {
    condition     = var.inference_memory_mb >= 128 && var.inference_memory_mb <= 10240
    error_message = "inference_memory_mb debe estar entre 128 y 10240."
  }
}

variable "zip_functions" {
  description = "Mapa de nombre logico a definicion de funcion empaquetada como zip. La clave se concatena al prefijo og-{env}- para formar el nombre de la funcion."
  type = map(object({
    description             = string
    handler                 = string
    s3_key                  = optional(string)
    memory_mb               = optional(number, 512)
    timeout_seconds         = optional(number, 30)
    reserved_concurrency    = optional(number, -1)
    provisioned_concurrency = optional(number, 0)
    in_vpc                  = optional(bool, false)
    environment             = optional(map(string), {})
  }))
  default = {}
}

variable "vision_zip_s3_key" {
  description = "Clave del zip FIRMADO con vision (OpenCV), del mismo deposito de artefactos. La usan las funciones que miden la calidad de la foto del documento, que no declaran s3_key."
  type        = string
  default     = null
}

variable "container_functions" {
  description = "Mapa de nombre logico a definicion de funcion empaquetada como imagen de contenedor. Se crea un repositorio de ECR por entrada."
  type = map(object({
    description             = string
    image_tag               = optional(string, "v1")
    architecture            = optional(string, "x86_64")
    memory_mb               = optional(number, null)
    timeout_seconds         = optional(number, 300)
    ephemeral_storage_mb    = optional(number, 2048)
    reserved_concurrency    = optional(number, -1)
    provisioned_concurrency = optional(number, 0)
    in_vpc                  = optional(bool, false)
    environment             = optional(map(string), {})
  }))
  default = {}
}

variable "artifacts_bucket_name" {
  description = "Bucket que contiene los artefactos zip de las funciones y de la capa compartida. Se aprovisiona fuera de este modulo, normalmente por el pipeline de CI."
  type        = string
  default     = ""
}

variable "shared_layer_s3_key" {
  description = "Clave del objeto en el bucket de artefactos que contiene la capa compartida. Nulo desactiva la capa."
  type        = string
  default     = null
}

variable "vpc_config" {
  description = "Configuracion de red para las funciones marcadas con in_vpc. Nulo significa que ninguna funcion se despliega dentro de la VPC."
  type = object({
    subnet_ids         = list(string)
    security_group_ids = list(string)
  })
  default = null
}

variable "core_table_arn" {
  description = "ARN de la tabla single-table del dominio."
  type        = string
}

variable "capabilities_table_arn" {
  description = "ARN de la tabla del Registro de Capacidades. La API la lee sin scoping de tenant porque es catalogo de plataforma."
  type        = string
}

variable "locks_table_arn" {
  description = "ARN de la tabla de mutex distribuido."
  type        = string
}

variable "keystore_table_arn" {
  description = "ARN de la tabla de claves por inquilino (ADR-0019)."
  type        = string
}

variable "documents_bucket_name" {
  description = "Nombre del bucket de imagenes de documentos."
  type        = string
}

variable "documents_bucket_arn" {
  description = "ARN del bucket de imagenes de documentos."
  type        = string
}

variable "biometrics_bucket_arn" {
  description = "ARN del bucket de datos biometricos."
  type        = string
}

variable "biometrics_bucket_name" {
  description = "Nombre del bucket de datos biometricos."
  type        = string
}

variable "platform_kms_key_arn" {
  description = "ARN de la llave KMS de plataforma. Cifra las variables de entorno, las imagenes de ECR, las tablas y los depositos."
  type        = string
}

variable "extra_environment" {
  description = "Variables de entorno adicionales comunes a todas las funciones. El limite agregado de variables de entorno por funcion es 4 KB."
  type        = map(string)
  default     = {}
}

variable "ecr_retained_image_count" {
  description = "Numero de imagenes etiquetadas que se conservan por repositorio antes de expirar las mas antiguas."
  type        = number
  default     = 10
}

variable "log_retention_days" {
  description = "Dias de retencion de los log groups de las funciones."
  type        = number
  default     = 30
}

variable "log_kms_key_arn" {
  description = "ARN de la llave KMS para cifrar los log groups. Nulo usa el cifrado gestionado por el servicio."
  type        = string
  default     = null
}

variable "log_level" {
  description = "Nivel de registro que se inyecta como variable de entorno OG_LOG_LEVEL."
  type        = string
  default     = "INFO"
}

variable "enable_xray" {
  description = "Activa el trazado con X-Ray en todas las funciones."
  type        = bool
  default     = true
}

variable "tags" {
  description = "Etiquetas adicionales especificas de este modulo."
  type        = map(string)
  default     = {}
}

variable "code_signing_policy" {
  description = "Politica de la configuracion de firma de codigo ante un artefacto sin firma valida. `Enforce` rechaza el despliegue; `Warn` lo permite y deja registro. Aplica a las funciones zip y a su capa."
  type        = string
  default     = "Enforce"

  validation {
    condition     = contains(["Warn", "Enforce"], var.code_signing_policy)
    error_message = "code_signing_policy debe ser Warn o Enforce."
  }
}

variable "cognito_user_pool_id" {
  description = "Identificador del user pool cuyos tokens verifica el autorizador."
  type        = string
}

variable "cognito_allowed_client_ids" {
  description = "Clientes de aplicacion que admite el autorizador. Vacia, el codigo admite cualquiera del user pool."
  type        = list(string)
}

variable "specs_bucket_name" {
  description = "Nombre del deposito de especificaciones de flujo publicadas."
  type        = string
}

variable "specs_bucket_arn" {
  description = "ARN del deposito de especificaciones de flujo publicadas."
  type        = string
}

variable "event_bus_name" {
  description = "Nombre del bus de eventos de integracion."
  type        = string
}

variable "event_bus_arn" {
  description = "ARN del bus de eventos de integracion."
  type        = string
}

variable "tenant_ids" {
  description = "Inquilinos del entorno. Los recorre el barrido de purga."
  type        = list(string)
  default     = []
}

variable "dedicated_tenant_key_arns" {
  description = "Mapa de tenant_id a ARN de su CMK, solo para inquilinos del plan dedicado."
  type        = map(string)
  default     = {}
}

variable "enable_saga" {
  description = "Hay orquestador: se pasa OG_STATE_MACHINE_ARN."
  type        = bool
  default     = false
}

variable "state_machine_arn" {
  description = "ARN de la maquina de estados. Solo se usa con enable_saga."
  type        = string
  default     = null
}

variable "expiry_schedule_expression" {
  description = "Frecuencia del barrido que vence las sesiones sin decidir."
  type        = string
  default     = "rate(15 minutes)"
}

variable "bedrock_model_id" {
  description = "Modelo de Claude en Amazon Bedrock o perfil de inferencia geografico (con prefijo us., eu., apac., etc.). Obligatorio para la funcion api."
  type        = string
  default     = ""

  # Sin comodines, espacios ni ARN. Los perfiles `global.` no se admiten: sacan el
  # procesamiento de la geografia y su permiso es distinto.
  validation {
    condition = (var.bedrock_model_id == "" ||
    can(regex("^((us-gov|us|eu|apac|jp|au|ca|in)[.])?anthropic[.]claude-[a-z0-9.-]+(:[0-9]+)?$", var.bedrock_model_id)))
    error_message = "bedrock_model_id debe ser el identificador de un modelo anthropic.claude-* o de su perfil de inferencia geografico."
  }
}
