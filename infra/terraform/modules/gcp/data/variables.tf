variable "project_id" {
  description = "Identificador del proyecto de Google Cloud."
  type        = string
}

variable "env" {
  description = "Identificador del entorno (dev, stg, prd)."
  type        = string
}

variable "location_id" {
  description = "Ubicacion de las bases de datos de Firestore. Debe ser la misma region que la llave de Cloud KMS (una multirregion como nam5 no admite una llave de us-central1). Es inmutable una vez creada la base de datos."
  type        = string
  default     = "us-central1"
}

variable "shared_database_name" {
  description = "Nombre de la base de datos compartida. El valor (default) crea la base de datos por defecto del proyecto, que no puede eliminarse."
  type        = string
  default     = "(default)"
}

variable "tenants" {
  description = "Mapa de tenant_id a sus atributos. Los tenants con tier premium reciben una base de datos Firestore dedicada."
  type = map(object({
    tier         = optional(string, "standard")
    jurisdiction = optional(string, "")
  }))
  default = {}
}

variable "client_subjects" {
  description = "Mapa del `sub` (identificador unico) de la cuenta de servicio de cada comercio a su tenant_id."
  type        = map(string)
  default     = {}
}

variable "tenant_service_account_emails" {
  description = "Mapa de tenant_id a correo de su cuenta de servicio dedicada. Lo produce el modulo gcp/identity."
  type        = map(string)
  default     = {}
}

variable "cmek_key_name" {
  description = "Nombre completo de la llave de Cloud KMS que cifra la base de datos compartida. Cloud KMS Autokey no soporta Firestore, asi que debe declararse de forma explicita. Nulo usa el cifrado gestionado por Google."
  type        = string
  default     = null
}

variable "tenant_cmek_key_names" {
  description = "Mapa de tenant_id a nombre de llave de Cloud KMS para su base de datos dedicada. Si falta una entrada se usa cmek_key_name."
  type        = map(string)
  default     = {}
}

variable "enable_point_in_time_recovery" {
  description = "Recuperacion a un punto en el tiempo. Apagada en todos los entornos por decision del titular (23/12/2026): conserva hasta 7 dias lo borrado y la purga debe hacerlo desaparecer de inmediato."
  type        = bool
  default     = false
}

variable "enable_delete_protection" {
  description = "Impide el borrado de la base de datos desde la API. Debe estar activo en produccion."
  type        = bool
  default     = false
}

variable "runtime_service_account_email" {
  description = "Cuenta de servicio del runtime, con acceso a la base de datos compartida."
  type        = string
}

variable "provisioning_operator_members" {
  description = "Personas (user:) o grupos (group:) de Google que operan el alta de inquilinos y pueden escribir la base de plataforma. Se recomienda un grupo; el registro de auditoria de Google muestra a la persona que hizo cada alta. No admite cuentas de servicio, tampoco las de ejecucion de la API ni de la purga. Un grupo no debe contener la cuenta de la API ni la de la purga: Terraform no puede comprobarlo."
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for member in var.provisioning_operator_members :
      can(regex("^(user|group):[a-z0-9_+-]+([.'][a-z0-9_+-]+)*@([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z]{2,}$", lower(member))) &&
      can(regex("^(user|group):", member)) &&
      !endswith(lower(member), ".gserviceaccount.com")
    ])
    error_message = "Cada operador del alta debe ser user:persona@dominio o group:grupo@dominio; no se admiten cuentas de servicio."
  }
}
