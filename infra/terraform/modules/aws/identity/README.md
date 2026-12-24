# Modulo `aws/identity`

## Que crea

- **Cognito User Pool** con atributo inmutable `custom:tenant_id`, politica de contrasena estricta y
  trigger de **pre token generation V3_0**, necesario para agregar `tenant_id` al token de acceso de
  `client_credentials`. Exige el plan `ESSENTIALS` o `PLUS` (con proteccion avanzada), con costo por uso.
- **Dominio, servidor de recursos y dos clientes `client_credentials` por inquilino** (solicitante y
  revisor). El inquilino de cada
  cliente queda escrito en la tabla core (`PLATFORM#CONFIG` / `KEY#cognito/clients/<id>/tenant_id`);
  sin ese item no se emite token. El identificador sale en `aws_tenant_client_ids`.
- **Cliente de aplicacion** con secreto, solo flujos SRP y refresh. Hoy el trigger no emite token a
  este flujo, asi que no se usa; lo mismo ocurre con el rol tenant-scoped.
- **Proveedor OIDC de IAM** apuntando al emisor del user pool, requisito de `AssumeRoleWithWebIdentity`.
- **Rol tenant-scoped** cuya trust policy permite `sts:AssumeRoleWithWebIdentity` **y** `sts:TagSession`,
  con `aud` fijado al cliente y `sts:TransitiveTagKeys` limitado a `TenantID`.
- **Politicas ABAC**: DynamoDB por `dynamodb:LeadingKeys` (con `Deny` explicito de `Scan`) y S3 por
  prefijo `tenants/${aws:PrincipalTag/TenantID}/`, mas uso de KMS condicionado por
  `kms:EncryptionContext:tenant`.
- **Rol de plataforma** opcional para operaciones transversales sin tenant.
- **Rol del operador del alta** (`og-{env}-provisioning-operator`), solo si
  `provisioning_operator_principals` tiene valores. Lo asumen personas para ejecutar
  `scripts/provision.py`; exige segundo factor salvo `provisioning_operator_require_mfa = false`
  y solo admite principales de otra cuenta declarada en `provisioning_operator_trusted_accounts`.
  Pruebas: `terraform test` en este modulo. Sus permisos y su riesgo residual estan en
  [`docs/16`](../../../../../docs/16-guia-de-despliegue-aws.md) §5.

## Como se usa

```hcl
module "identity" {
  source     = "../../modules/aws/identity"
  env        = var.env
  aws_region = var.aws_region

  pre_token_generation_lambda_arn = module.compute.identity_trigger_function_arns["pre-token-generation"]
  tenant_ids                      = toset(keys(var.tenants))
  core_table_name                 = module.data.core_table_name

  tenant_table_arns   = [module.data.core_table_arn]
  tenant_bucket_arns  = [module.storage.documents_bucket_arn, module.storage.biometrics_bucket_arn]
  tenant_kms_key_arns = values(module.kms.tenant_key_arns)

  provisioning_operator_principals = var.provisioning_operator_principals
  core_table_arn                   = module.data.core_table_arn
  capabilities_table_arn           = module.data.capabilities_table_arn
  specs_bucket_arn                 = module.storage.specs_bucket_arn
  platform_kms_key_arn             = module.kms.platform_key_arn

  mfa_configuration          = "ON"
  enable_deletion_protection = true
}
```

## Advertencias

- **`sts:TagSession` es obligatorio en la trust policy.** Si falta, la federacion sigue funcionando pero
  los principal tags se descartan sin error visible y todas las politicas de datos empiezan a denegar.
  Es el fallo mas comun de este patron.
- **El trigger debe fallar cerrado.** Un usuario sin tenant asignado no debe recibir token. Terraform no
  puede garantizarlo: es logica del codigo de la Lambda (`pre_token_generation`).
- **`dynamodb:LeadingKeys` protege la partition key de la tabla base.** Un **LSI** hereda la proteccion;
  un **GSI no**. Todo GSI debe llevar `TENANT#<tenantId>` como partition key propia, o queda fuera del
  perimetro IAM. Esto colisiona con los beacons del AWS Database Encryption SDK, cuyos GSI usan el
  beacon como PK: la resolucion es construir beacons compuestos que incorporen el tenant como primera
  parte.
- **La clave de condicion es plural y exige `ForAllValues:`** incluso para operaciones de item unico.
- **`Scan` escapa a `LeadingKeys`** porque no declara claves; por eso hay un `Deny` explicito.
- **Presupuesto de session tags:** el maximo por operacion de STS es **50**, con claves de hasta 128
  caracteres y valores de hasta 256. `TenantID` + `tier` + `jurisdiction` + `role` ya consumen cuatro;
  mantenga el conjunto minimo y estable.
- El `encryption context` usado al cifrar debe **coincidir exactamente** con el de los grants de KMS.
  Una discrepancia produce `AccessDeniedException` en el descifrado, no un fallo al cifrar, lo que la
  hace dificil de detectar en pruebas.
- `custom:tenant_id` es inmutable por diseno. Reasignar un usuario a otro tenant obliga a recrearlo.
