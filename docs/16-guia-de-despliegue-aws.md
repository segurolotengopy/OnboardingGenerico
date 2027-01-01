# 16 — Guía de despliegue en AWS

| Campo | Valor |
|---|---|
| **Estado** | Aprobado |
| **Versión** | 1.1.0 |
| **Última actualización** | 2026-08-21 |
| **Responsable** | SRE |
| **Audiencia** | SRE, ingeniería de plataforma, operador de la primera instalación |
| **Documentos relacionados** | [00 — Índice](00-indice.md) · [10 — Multinube](10-multicloud-aws-gcp.md) · [17 — Despliegue GCP](17-guia-de-despliegue-gcp.md) · [18 — Desarrollo local](18-desarrollo-local.md) |

**Resumen ejecutivo.** Procedimiento lineal y verificable para llevar el sistema a producción en AWS: prerrequisitos, topología de cuentas y separación de entornos, bootstrap del backend de Terraform, orden de aplicación de módulos con sus decisiones irreversibles señaladas, alta de un tenant nuevo, construcción y publicación de imágenes, carga de la primera especificación de flujo, prueba de humo de extremo a extremo y lista de verificación de producción. Cada paso indica el comando exacto, el resultado esperado y el diagnóstico del error más frecuente.

> **Cómo leer esta guía.** Es un procedimiento lineal. Los bloques marcados `> **Decisión requerida:**` son puntos donde el operador debe elegir y la elección tiene consecuencias difíciles de revertir. **No los saltee.** Los comandos asumen `bash` y la CLI de AWS versión 2.
>
> La disposición real del IaC es `infra/terraform/envs/{dev,stg,prd}` con módulos en `infra/terraform/modules/aws/*`. Los `README.md` de cada módulo son la fuente autoritativa de sus variables y salidas; esta guía describe el **procedimiento**, no la interfaz de los módulos.

---

## 1. Prerrequisitos

### 1.1 Herramientas

| Herramienta | Versión mínima | Verificación |
|---|---|---|
| Terraform u OpenTofu | 1.6 | `terraform version` / `tofu version` |
| CLI de AWS | 2.15 | `aws --version` |
| Docker | 24 | `docker --version` |
| Python | 3.14 (3.11 en adelante admisible) | `python3 --version` |
| `jq` | 1.6 | `jq --version` |
| `git` | 2.40 | `git --version` |

```bash
# Verificación rápida de todo el conjunto
for c in "terraform version" "aws --version" "docker --version" "python3 --version" "jq --version"; do
  printf '%-22s ' "$c"; $c 2>&1 | head -1
done
```

### 1.2 Conocimiento previo

Esta guía asume familiaridad con IAM, VPC y Terraform. No explica esos conceptos. Si el equipo no los domina, la instalación no debe hacerse desde esta guía.

### 1.3 Lecturas obligatorias antes de empezar

| Documento | Por qué |
|---|---|
| [05 — Multitenancy](05-multitenancy-y-aislamiento.md) | El esquema de claves **no es retrofit-able** |
| [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) §6 | La longitud de beacon es **irreversible** |
| [11 — Cumplimiento normativo](11-cumplimiento-normativo.md) §2 | La región determina la jurisdicción |
| [12 — Retención y borrado](12-retencion-y-borrado.md) §7 | La política de retención la fija el cliente |

## 2. Cuentas y separación de entornos

### 2.1 Topología de cuentas

```mermaid
graph TB
    ORG["Organización"]
    ORG --> MGMT["Cuenta de gestión<br/>facturación, políticas de control de servicio"]
    ORG --> SEC["Cuenta de seguridad<br/>agregación de logs, rastros"]
    ORG --> SHARED["Cuenta compartida<br/>registro de imágenes, backend de estado"]
    ORG --> DEV["Cuenta dev"]
    ORG --> STG["Cuenta stg"]
    ORG --> PRD_EU["Cuenta prd-eu<br/>célula UE"]
    ORG --> PRD_LA["Cuenta prd-latam<br/>célula LATAM"]

    style PRD_EU fill:#132f4c,color:#fff
    style PRD_LA fill:#132f4c,color:#fff
```

> **Decisión requerida:** ¿una cuenta por entorno o una cuenta con separación por etiquetas?
>
> **Recomendación firme: una cuenta por entorno, y cuentas separadas por dominio de residencia de datos.** Motivos:
> - **La cuota compartida de operaciones criptográficas de KMS es por cuenta y región.** Compartir cuenta entre producción y preproducción significa que una prueba de carga puede agotar la cuota de producción.
> - La residencia de datos se demuestra mejor con una frontera de cuenta que con una convención de etiquetas.
> - El aislamiento de radio de impacto de un error de IAM es total entre cuentas.
>
> **Si elige cuenta única**, documente por qué, aplique políticas de control de servicio que impidan crear recursos fuera de la región permitida, y acepte que la cuota de KMS es compartida.

### 2.2 Nomenclatura y etiquetas

| Elemento | Convención |
|---|---|
| Recursos | `og-{env}-{componente}` — p. ej. `og-prd-core`, `og-prd-artifacts` |
| Entornos | `dev`, `stg`, `prd` (los tres directorios de `infra/terraform/envs/`) |
| Etiquetas obligatorias | `project=onboarding-generico`, `env`, `owner`, `data-classification`, `cost-center` |

Las etiquetas obligatorias se aplican por defecto con `default_tags` en el proveedor y se **exigen** con una política de control de servicio que deniega la creación de recursos sin ellas.

### 2.3 Creación de perfiles

```bash
aws configure --profile og-prd-eu
# region: eu-west-1
# output: json

aws sts get-caller-identity --profile og-prd-eu
```

> **Decisión requerida:** ¿qué región para cada célula?
>
> Consecuencias de la elección:
> - **La región determina la jurisdicción de los datos.** Titulares de la UE → región de la UE. Ningún país LATAM del alcance tiene decisión de adecuación de la Comisión Europea.
> - **La cuota compartida de operaciones criptográficas de KMS depende de la región:** 100.000 req/s en us-east-1, us-west-2 y eu-west-1; 20.000 en us-east-2, ap-southeast-1/2, ap-northeast-1, eu-central-1 y eu-west-2; 10.000 en el resto. Si prevé volumen alto, esta diferencia es material.
> - La disponibilidad de servicios y modelos varía por región.
>
> **Recomendación:** `eu-west-1` para la célula UE y `us-east-1` para la célula LATAM, salvo que un requisito de residencia específico exija otra cosa.

## 3. Bootstrap del backend de Terraform

El estado de Terraform contiene identificadores de recursos y, potencialmente, valores sensibles. Se aloja fuera del entorno que gestiona.

> **El bucket de estado se aprovisiona FUERA del árbol de Terraform del entorno**, porque no puede depender de sí mismo. En producción vive además en **una cuenta distinta** de la del entorno, para que un incidente en `prd` no comprometa también su estado.

> **Los roles de ejecución no acceden al bucket de estado.** Ni las funciones ni los demás roles que usa el sistema al funcionar reciben permisos sobre ese bucket o sobre su clave KMS: sus políticas no los nombran, y la política del bucket y de la clave no debe concederles acceso. Solo lo usa el rol de despliegue.

```bash
export OG_ENV=prd
export OG_REGION=eu-west-1
export OG_PROFILE=og-shared
export OG_STATE_BUCKET="og-${OG_ENV}-tfstate-$(aws sts get-caller-identity --profile "$OG_PROFILE" --query Account --output text)"

# 1. Bucket de estado, con versionado y cifrado
aws s3api create-bucket \
  --bucket "$OG_STATE_BUCKET" \
  --region "$OG_REGION" \
  --create-bucket-configuration LocationConstraint="$OG_REGION" \
  --profile "$OG_PROFILE"

aws s3api put-bucket-versioning \
  --bucket "$OG_STATE_BUCKET" \
  --versioning-configuration Status=Enabled \
  --profile "$OG_PROFILE"

aws s3api put-bucket-encryption \
  --bucket "$OG_STATE_BUCKET" \
  --server-side-encryption-configuration \
    '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}' \
  --profile "$OG_PROFILE"

aws s3api put-public-access-block \
  --bucket "$OG_STATE_BUCKET" \
  --public-access-block-configuration \
    "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" \
  --profile "$OG_PROFILE"

# 2. (Opcional) Tabla de bloqueo clásica. Ver la decisión de abajo.
aws dynamodb create-table \
  --table-name "og-${OG_ENV}-tflock" \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST \
  --region "$OG_REGION" \
  --profile "$OG_PROFILE"
```

> **Decisión requerida: ¿bloqueo nativo del bucket o tabla de bloqueo?**
>
> El bloqueo por tabla sigue funcionando, pero desde la versión 5 del proveedor de AWS se prefiere `use_lockfile`, que usa el propio bucket y **evita mantener una tabla adicional**. `backend.tf.example` documenta ambos. **Recomendación: `use_lockfile`**, y omitir el paso 2.

Configuración del backend:

```bash
cd infra/terraform/envs/prd
cp backend.tf.example backend.tf
# Sustituya los marcadores REEMPLAZAR- por los valores reales
terraform init
```

```hcl
# infra/terraform/envs/prd/backend.tf — extracto
terraform {
  backend "s3" {
    bucket       = "og-prd-tfstate-111122223333"
    key          = "onboarding-generico/prd/terraform.tfstate"
    region       = "eu-west-1"
    encrypt      = true
    kms_key_id   = "arn:aws:kms:eu-west-1:111122223333:key/…"
    use_lockfile = true
  }
}
```

También hay que preparar las variables del entorno:

```bash
cp terraform.tfvars.example terraform.tfvars
# Revise cada valor. Los marcados como irreversibles se tratan en §4.2 y §4.3.
```

> ⚠️ **Un mismo directorio de Terraform tiene un solo backend**, aunque despliegue en dos nubes. Use el bloque de S3 **o** el de almacenamiento de GCP, nunca ambos.

**Solución de problemas:**

| Síntoma | Causa | Solución |
|---|---|---|
| `BucketAlreadyExists` | El nombre de bucket es global | El sufijo con el identificador de cuenta ya lo evita; verifique que la variable se expandió |
| `IllegalLocationConstraintException` | `us-east-1` no admite `LocationConstraint` | Omita `--create-bucket-configuration` para `us-east-1` |
| `Error acquiring the state lock` | Ejecución anterior interrumpida | `terraform force-unlock <ID>` **solo** tras confirmar que no hay otra ejecución activa |

## 4. Orden de aplicación de módulos

El orden **importa**: hay dependencias que Terraform no puede inferir entre estados separados, y hay decisiones irreversibles que deben tomarse temprano.

```mermaid
graph TB
    M0["bootstrap<br/>backend de estado (fuera del árbol)"] --> M2["aws_kms<br/>CMK raíz, keystore de branch keys"]
    M2 --> M1["aws_networking<br/>VPC, subredes, endpoints"]
    M1 --> M3["aws_data<br/>tabla de dominio, GSI, stream"]
    M3 --> M4["aws_storage<br/>buckets, ciclos de vida, Object Lock"]
    M4 --> M5["aws_identity<br/>pool de usuarios, hook de token, roles por tenant"]
    M5 --> M6["aws_compute<br/>funciones, repositorios de imagen, capas"]
    M6 --> M7["aws_orchestration<br/>apagado en el primer despliegue"]
    M7 --> M8["aws_api<br/>gateway, WAF, dominio"]
    M8 --> M9["aws_observability<br/>logs, alarmas, cuadros de mando, rastro"]
    M9 --> M10["aws_gdpr<br/>purga, barrido programado,<br/>alarmas de cumplimiento"]

    style M2 fill:#5a2020,color:#fff
    style M3 fill:#5a2020,color:#fff
```

Los dos módulos marcados contienen las decisiones irreversibles, y por eso `aws_kms` va **primero**: la CMK raíz y las longitudes de índice deben existir y estar bien antes de que se escriba el primer registro.

`aws_gdpr` merece una nota: adjunta al rol propio de la función de purga los permisos de supresión (datos, claves y versiones de objetos), y añade tres alarmas de cumplimiento (cola de fallos no vacía, errores de la función, y retraso del consumo del stream). Es el módulo que materializa [12 — Retención y borrado](12-retencion-y-borrado.md).

### 4.1 `aws_networking`

```bash
cd infra/terraform/envs/prd
terraform apply -target=module.aws_kms          # primero: contiene decisiones irreversibles (§4.2)
terraform apply -target=module.aws_networking
```

> **Decisión requerida:** ¿VPC privada con endpoints, o funciones sin VPC?
>
> | Opción | A favor | En contra |
> |---|---|---|
> | **Sin VPC** | Sin arranque en frío adicional; sin coste de endpoints; más simple | El tráfico hacia servicios de AWS sale por la red pública de AWS (cifrado, pero sin perímetro privado) |
> | **Con VPC y endpoints** | Perímetro privado demostrable ante auditoría; control de egreso hacia proveedores | Coste de los endpoints de interfaz; NAT para el egreso a internet; más piezas |
>
> **Recomendación:** con VPC y endpoints para producción. La capacidad de demostrar que el tráfico hacia el almacén de datos y hacia KMS no atraviesa internet es un argumento de auditoría que se pide con frecuencia. Para `dev`, sin VPC.

Endpoints necesarios si elige VPC: gateway para el almacén de objetos y para el almacén de dominio; interfaz para KMS, gestor de secretos, registro de imágenes (API y Docker), logs y el orquestador.

### 4.2 `aws_kms` — decisiones irreversibles

```bash
terraform apply -target=module.aws_kms
```

Crea la CMK de plataforma, una CMK por cada inquilino del plan dedicado (`premium`, `dedicated` o `dedicado`), sus alias, grants y políticas de clave. La tabla de claves por inquilino la crea `aws_data`, sin recuperación a un punto en el tiempo ([ADR-0019](adr/0019-cifrado-de-campos-propio-en-aws.md)). Las decisiones sobre beacons de esta sección no afectan hoy al Terraform, que no tiene esa variable.

> **Decisión requerida (1/3): ¿rotación automática de la CMK raíz?**
>
> **Sí, siempre.** `enable_key_rotation = true`. La rotación es anual (365 días), el material antiguo se retiene para descifrar el histórico, y el sobrecoste es del orden de 1 USD al mes por clave. No hay argumento en contra.

> **Decisión requerida (2/3): ¿ventana de espera para la destrucción de claves?**
>
> El rango es de **7 a 30 días**, con mínimo de 7. Consecuencias:
> - Una ventana **corta (7 días)** acelera el crypto-shredding, y deja menos margen para revertir una destrucción errónea.
> - Una ventana **larga (30 días)** es más segura operativamente y alarga el plazo de borrado comprometible.
>
> **Recomendación: 7 días para las branch keys de tenant y 30 días para la CMK raíz.** La destrucción de una branch key es una operación prevista (fin de contrato); la de una CMK raíz sería catastrófica y merece el máximo margen.
>
> Ver [12](12-retencion-y-borrado.md) §6.5 sobre el plazo comprometido de 35 días.

> **Decisión requerida (3/3) — LA MÁS IMPORTANTE: longitudes de beacon.**
>
> 🔴 **Esta decisión es IRREVERSIBLE.** La longitud del beacon se mide **en bits** y **no puede cambiarse después de escribir registros**. Los beacons solo se calculan para registros nuevos: no hay migración barata.
>
> Antes de aplicar este módulo:
> 1. Estime la población de valores únicos **por tenant grande**, no global, para cada campo indexable.
> 2. Aplique `2 ≤ colisiones < √(Población)` con `colisiones = Población × 2^(−longitud)`; la regla simple es `b = log₂(p) − 1`.
> 3. Recuerde el mínimo de **16 valores únicos** de población.
> 4. **No indexe campos de baja cardinalidad y alta sensibilidad** (nacionalidad, condición de PEP, nivel de riesgo): el beacon filtra la distribución.
> 5. Registre la decisión en un ADR.
>
> Valores propuestos por defecto (ver [06](06-criptografia-y-gestion-de-claves.md) §6.3): `correo_normalizado` 19 bits, `numero_documento_normalizado` 19 bits, `telefono_normalizado` 16 bits, `referencia_externa` 19 bits.
>
> **Y todo beacon debe llevar el `tenant_id` como primera parte de su campo virtual**, o el índice queda fuera del perímetro IAM.

```hcl
# infra/terraform/envs/prd/terraform.tfvars — extracto
beacon_lengths = {
  correo_normalizado           = 19
  numero_documento_normalizado = 19
  telefono_normalizado         = 16
  referencia_externa           = 19
}
kms_root_deletion_window_days   = 30
kms_branch_deletion_window_days = 7
```

### 4.3 `aws_data` y `aws_storage` — la otra decisión irreversible

```bash
terraform apply -target=module.aws_data -target=module.aws_storage
```

> **Decisión requerida: esquema de claves.**
>
> 🔴 **`dynamodb:LeadingKeys` no es retrofit-able sin migración de datos.** Toda partition key debe empezar por `TENANT#<tenant_id>` **desde el primer registro**.
>
> Y: **todo GSI debe llevar el tenant en su partition key.** `LeadingKeys` protege la tabla base y los índices locales, pero **no los globales**. Un GSI sin tenant en su clave queda fuera del perímetro IAM.
>
> El módulo crea la tabla con el esquema de [03](03-modelo-de-dominio.md) §4. **No lo modifique** sin releer ese documento entero.

Verificación tras aplicar:

```bash
aws dynamodb describe-table --table-name "og-${OG_ENV}-core" \
  --profile "$OG_PROFILE" --region "$OG_REGION" \
  | jq '{
      pk: .Table.KeySchema,
      gsis: [.Table.GlobalSecondaryIndexes[]? | {name: .IndexName, keys: .KeySchema}],
      billing: .Table.BillingModeSummary.BillingMode,
      pitr: .Table.TableStatus
    }'
```

**Compruebe que las cuatro claves de partición de los GSI empiezan por `TENANT#`.** Si alguna no lo hace, deténgase aquí.

> **Decisión requerida: ¿modo de capacidad bajo demanda o aprovisionada?**
>
> **Recomendación: bajo demanda.** El tráfico de onboarding es irregular por naturaleza (campañas, horarios, estacionalidad) y el coste de aprovisionar para el pico supera al de pagar por uso. Reevalúe cuando el volumen sea estable y predecible.

El módulo `aws_storage` crea los buckets (el sufijo es el identificador de la cuenta):

| Bucket | Propósito | Configuración crítica |
|---|---|---|
| `og-{env}-documents-{cuenta}` | Imágenes de documentos de identidad | Versionado, cifrado con la CMK de plataforma, sin acceso público, ciclo de vida por clase de dato |
| `og-{env}-biometrics-{cuenta}` | Selfie y foto de referencia | Ídem, con retención propia |
| `og-{env}-staging-{cuenta}` | Artefactos intermedios efímeros | Ídem, retención corta |
| `og-{env}-evidence-{cuenta}` | Evidencias selladas | Ídem + **Object Lock** |
| `og-{env}-specs-{cuenta}` | Especificaciones de flujo publicadas | Versionado, cifrado por defecto con la CMK de plataforma |

Las claves de objeto de los tres primeros llevan el prefijo `tenants/<tenant>/...`, que es el que escribe el adaptador de almacenamiento y el que restringen las políticas ABAC (`tenants/${aws:PrincipalTag/TenantID}/*`). El adaptador usa el bucket de documentos para los documentos y el de biometría para la selfie y la foto de referencia.

Cada función Lambda recibe solo las variables `OG_` que su código lee; el detalle por función y sus permisos está en el README de `infra/terraform/modules/aws/compute`. Los nombres de tabla no se pasan: el código los arma como `og-{env}-{componente}`. Las subidas del cliente a `documents` y `biometrics` exigen `If-None-Match`.

> **Decisión requerida: ¿Object Lock en modo de gobernanza o de cumplimiento?**
>
> - **Gobernanza:** un principal con permiso especial puede eliminar la retención. Útil si se equivoca en la configuración.
> - **Cumplimiento:** **nadie**, ni la cuenta raíz, puede eliminar el objeto antes del plazo.
>
> **Recomendación: cumplimiento en producción, gobernanza en preproducción.** El modo de cumplimiento es lo que sostiene la afirmación de inmutabilidad ante un auditor. Y es irreversible por objeto: pruebe primero en preproducción.

### 4.4 `aws_identity`

```bash
terraform apply -target=module.aws_identity
```

Crea el pool de usuarios (plan Essentials, o Plus con protección avanzada), el dominio, el servidor de recursos, dos clientes `client_credentials` por inquilino (solicitante y revisor), el disparador V3_0 (`pre_token_generation`) y los roles con alcance de tenant. Aplíquelo junto con `aws_compute`: se necesitan mutuamente.

> **Decisión requerida: ¿un pool de usuarios compartido o uno por tenant?**
>
> | Opción | Cuándo |
> |---|---|
> | **Pool compartido** con `tenant_id` en los claims | Caso general. Más simple, escala sin límite práctico |
> | **Pool por tenant** | Cuando el tenant exige su propio proveedor de identidad federado con configuración específica |
>
> **Recomendación: pool compartido**, con federación por tenant cuando haga falta. El aislamiento no depende del pool sino de los claims y de la política ABAC.

Verificación crítica del comportamiento **fail-closed**:

```bash
# Debe FALLAR: un principal sin tenant asignado no debe obtener token
aws cognito-idp admin-initiate-auth \
  --user-pool-id "$OG_USER_POOL_ID" \
  --client-id "$OG_CLIENT_ID" \
  --auth-flow ADMIN_USER_PASSWORD_AUTH \
  --auth-parameters USERNAME=usuario-sin-tenant,PASSWORD='...' \
  --profile "$OG_PROFILE" 2>&1 | grep -q "error" \
  && echo "OK: fail-closed correcto" \
  || echo "FALLO CRITICO: se emitio token sin tenant"
```

Si esa verificación no pasa, **no continúe**. Un token sin tenant es una credencial de acceso potencialmente universal.

### 4.5 `aws_compute`

```bash
terraform apply -target=module.aws_compute
```

El primer despliegue lleva cinco funciones zip (`pre-token-generation`, `authorizer`, `api`, `expire-sessions` y `gdpr-purge`, con manejadores en `onboarding_generico.handlers.aws.lambda_handlers`) y ninguna de imagen; cada una con su rol. Hay dos zips (`scripts/build_lambda_zip.py`, variantes `base` y `vision`): `api` mide la calidad de la foto del documento con OpenCV y usa el de `vision` (variable `aws_vision_zip_s3_key`, sin `s3_key` propio); las otras cuatro usan el `base` en su `s3_key`. Las de la tabla siguiente corresponden al diseño con saga.

> ⚠️ **Riesgo pendiente de medir: arranque en frío de `api`.** En los ejemplos de los tres entornos, `api` tiene 1.024 MB de memoria, el tiempo de espera por defecto de 30 s y ninguna concurrencia aprovisionada. El arranque en frío cargando OpenCV y numpy no está medido: mídalo en el primer despliegue, antes de que la función reciba tráfico, y ajuste memoria, tiempo de espera o concurrencia según el resultado.

> **Decisión requerida: modelo de lectura de documentos (`aws_bedrock_model_id`).** Terraform lo entrega a `api` como `OG_BEDROCK_MODEL_ID` y permite `bedrock:InvokeModel` solo sobre él; sin valor, `plan` falla si se declara `api`. Los trabajos de purga y vencimiento no lo usan. Antes del primer despliegue, compruebe **en la consola de Amazon Bedrock** de la cuenta y la región: que el modelo de Claude elegido esté disponible, si se invoca directo o solo mediante un perfil de inferencia, que la cuenta tenga acceso a él y su cuota. La disponibilidad cambia: esta guía no nombra ningún modelo.
>
> - **Modelo** (`anthropic.claude-…`): el permiso nombra ese modelo en la región del despliegue.
> - **Perfil geográfico** (`us.`, `eu.`, `apac.`, etc.): el permiso nombra el perfil y, solo a través de él (`bedrock:InferenceProfileArn`), el modelo en cada región de destino, según la [documentación oficial](https://docs.aws.amazon.com/bedrock/latest/userguide/geographic-cross-region-inference.html) (consultada el 23/12/2026). Las regiones se leen de Bedrock al planificar, así que quien despliega necesita `bedrock:GetInferenceProfile`. La imagen del documento puede procesarse fuera de la región de origen, dentro de la geografía; si una política de la organización restringe regiones, debe permitir las de destino.
> - **Perfil `global.`:** no se admite.
>
> **Sin verificar en una cuenta real** que estos permisos basten.

> **Decisión requerida: dimensionado de memoria de las funciones.**
>
> El rango real es de **128 MB a 10.240 MB** en incrementos de 1 MB, y la vCPU se asigna proporcionalmente a la memoria.
>
> ⚠️ **No aplique el límite de 3.008 MB ni ningún requisito ligado a AVX-512.** Ese límite fue el máximo histórico hasta diciembre de 2020 y **no existe ningún requisito de memoria vinculado a AVX-512**: la documentación cubre AVX2 (vectores de 256 bits) y `arm64` usa NEON. Capar a 3.008 MB deja rendimiento y CPU sobre la mesa. Ver [20](20-fe-de-erratas-del-spec-original.md) §4.
>
> **Dimensione por perfil de rendimiento medido**, no por límites inexistentes. Punto de partida:
>
> | Función | Memoria inicial | Nota |
> |---|---|---|
> | `api-service` | 1.024 MB | Latencia sensible |
> | `step-worker-ocr` | 1.024 MB | Espera de red |
> | `step-worker-extraction` | 1.024 MB | Espera de red |
> | `step-worker-facematch` | 3.008–10.240 MB | **Mida**: es el único que se beneficia de CPU alta |
> | `step-worker-mrz` | 256 MB | Cómputo trivial |
> | `purge-worker` | 512 MB | Lote |
> | `token-hook` | 256 MB | En la ruta crítica de autenticación |

> **Decisión requerida: ¿concurrencia aprovisionada?**
>
> Reduce el arranque en frío en la ruta síncrona a costa de un pago fijo. **Recomendación: sí para `api-service` y `token-hook`** en producción, dimensionada al p50 de concurrencia. Para el resto, no.

### 4.5.1 Firma de los paquetes zip (ADR-0018)

Se arman y firman dos paquetes, con el mismo perfil:

```bash
python scripts/build_lambda_zip.py --output api-v1.zip                          # base
python scripts/build_lambda_zip.py --variant vision --output api-vision-v1.zip  # con OpenCV
```

Las funciones zip solo se despliegan si su paquete está firmado por el perfil de AWS Signer del entorno (`code_signing_policy = "Enforce"`). El depósito de artefactos debe tener versionado habilitado. Como el perfil lo crea este mismo módulo, se aplica primero solo el perfil:

```bash
# Signer y el deposito de artefactos viven en la cuenta del ENTORNO, no en la del
# estado: use el perfil de la cuenta del entorno, no `og-shared`.
export OG_ENV_PROFILE=REEMPLAZAR-perfil-de-la-cuenta-del-entorno
export OG_ARTIFACTS=REEMPLAZAR-og-artifacts-${OG_ENV}   # = aws_artifacts_bucket_name

terraform apply -target='module.aws_compute[0].aws_signer_signing_profile.lambda'
# Nombre del perfil creado (tambien es la salida `aws_signing_profile_name` tras un apply completo).
# Se filtra por el prefijo del entorno y se toma el mas reciente si hubiera varios.
export OG_SIGNING_PROFILE=$(aws signer list-signing-profiles --profile "$OG_ENV_PROFILE" \
  --query "sort_by(profiles[?starts_with(profileName, 'og_${OG_ENV}_lambda_') && status=='Active'], &createdAt)[-1].profileName" \
  --output text)

# firmar ZIP [PREFIJO]: sube ZIP, lo firma, comprueba que el objeto firmado sale de ese
# ZIP e imprime la clave firmada. El mismo argumento es lo que se sube y lo que se firma.
firmar() {
  local zip=$1 prefix=${2:-lambdas/} version job key
  # 1. Subir el zip sin firmar y anotar su versión de objeto
  version=$(aws s3api put-object --profile "$OG_ENV_PROFILE" --bucket "$OG_ARTIFACTS" \
    --key "unsigned/$zip" --body "$zip" --query VersionId --output text) || return 1
  # 2. Iniciar el trabajo de firma
  job=$(aws signer start-signing-job --profile "$OG_ENV_PROFILE" \
    --profile-name "$OG_SIGNING_PROFILE" \
    --source "s3={bucketName=$OG_ARTIFACTS,key=unsigned/$zip,version=$version}" \
    --destination "s3={bucketName=$OG_ARTIFACTS,prefix=$prefix}" \
    --query jobId --output text) || return 1
  # 3. Esperar a que termine (consulta cada 20 s)
  aws signer wait successful-signing-job --profile "$OG_ENV_PROFILE" --job-id "$job" || return 1
  # 4. Obtener la clave del objeto firmado
  key=$(aws signer describe-signing-job --profile "$OG_ENV_PROFILE" --job-id "$job" \
    --query signedObject.s3.key --output text) || return 1
  # 5. Comprobar: el firmado conserva cada archivo del zip construido y es de la misma variante
  aws s3api get-object --profile "$OG_ENV_PROFILE" --bucket "$OG_ARTIFACTS" --key "$key" \
    "signed-$zip" > /dev/null || return 1
  python3 - "$zip" "signed-$zip" <<'PY' || return 1
import sys, zipfile
built, signed = ({i.filename: i.CRC for i in zipfile.ZipFile(p).infolist()} for p in sys.argv[1:])
vision = "cv2/__init__.py"
if not (built.items() <= signed.items() and (vision in built) == (vision in signed)):
    sys.exit(f"{sys.argv[2]} no corresponde a {sys.argv[1]}: no use esa clave")
PY
  echo "clave firmada de $zip: $key"
}

firmar api-v1.zip         # base
firmar api-vision-v1.zip  # con OpenCV
```

Ponga la clave firmada de `api-v1.zip` en el `s3_key` de cada función que usa el zip `base` y la de `api-vision-v1.zip` en `aws_vision_zip_s3_key` (la función `api` no declara `s3_key`), todo en `terraform.tfvars`, y aplique. Terraform rechaza el plan si una función sin visión apunta a la misma clave que `aws_vision_zip_s3_key`; no comprueba el contenido del objeto, eso lo hace el paso 5. Un zip sin firma válida hace fallar el despliegue; solo se bloquean despliegues nuevos, no el código ya desplegado. Las funciones de imagen de contenedor no admiten esta firma (ver el ADR-0018 y la compensación allí descrita). El flujo automático de publicación queda para el primer despliegue, porque exige un rol OIDC y una cuenta.

**Capa compartida.** Si define `shared_layer_s3_key`, la capa también debe estar firmada por el mismo perfil, o Lambda rechaza la función. Fírmela con `firmar shared-layer-v1.zip layers/` y ponga la clave firmada que imprime en `shared_layer_s3_key`, no la del zip sin firmar.

**Volver a `Warn` en dev.** `Warn` permite desplegar un zip sin firma válida y deja registro de la advertencia. Conviene solo de forma temporal en `dev`: para migrar funciones que aún no tienen artefacto firmado, o para depurar un problema de firma sin bloquear el despliegue. Para activarlo, ponga `code_signing_policy = "Warn"` en el módulo `aws_compute` de `envs/dev/main.tf` y aplique; para volver a `Enforce`, restablezca el valor y aplique. No lo use en `stg` ni en `prd`.

### 4.6 `aws_orchestration`, `aws_api`, `aws_observability` y `aws_gdpr`

```bash
terraform apply   # ya sin -target: el resto en un solo plan
```

**El orquestador está apagado por defecto** (`aws_enable_saga = false`): no se crean máquinas de estado, roles ni alarmas de la saga. Antes de encenderlo faltan los manejadores de sus pasos. La API publica las rutas de `api/openapi.yaml` más `GET /healthz`, con la caché del autorizador en 0.

**Barrido de vencimiento.** Una regla programada invoca `expire-sessions` con `{"mode": "EXPIRY_SWEEP"}` cada 15 minutos (`aws_expiry_schedule_expression`). Recorre los inquilinos de `tenants` y exige que el principal `svc-gdpr` tenga la concesión `tenant:purge` en cada uno.

**Claves de API.** Salvo `healthz`, las rutas exigen la cabecera `x-api-key` además del token. Terraform crea una clave y un plan de uso (límite de tasa y cuota) por cada entrada de `aws_tenant_usage_plans`; el operador entrega la clave al requirente por un canal seguro a partir de la salida `aws_tenant_api_key_values` (sensible). Un inquilino sin plan de uso no tiene clave y el gateway responde 403. La clave solo limita y mide el consumo: la identidad la da el token. `tenants` y `aws_tenant_usage_plans` deben nombrar los mismos inquilinos; si no, `terraform plan` falla.

**Marcas de sellado.** Al purgar, la aplicación deja un objeto vacío en cada clave de subida entregada. En los depósitos de documentos y biometría esos objetos expiran pasado un día.

**Límites y pendientes conocidos.**

- Con un token propio y la clave de API de otro inquilino se consume la cuota ajena y se elude el límite propio, sin acceso a datos. Se corregiría atando la clave al inquilino en el autorizador.
- El barrido de vencimiento necesita la concesión `tenant:purge` del principal `svc-gdpr` en cada inquilino; la escribe el alta.
- `OG_COGNITO_ALLOWED_CLIENT_IDS` viaja en las variables de entorno del autorizador, que tienen un tope de 4 KB en total. Estimación: unos 69 inquilinos. Cálculo: 4096 bytes, menos unos 370 de nombres y valores de las demás variables de esa función (entorno `prd`, región `us-east-1`), dividido por 54 bytes por inquilino (dos identificadores de 26 caracteres, cada uno con su coma). Antes de acercarse a esa cifra, la lista debe pasar a leerse del mapa cliente→inquilino que ya existe en la tabla `core`.

> **Decisión requerida: ¿Standard puro o el patrón anidado Standard + Express?**
>
> **Recomendación: anidado.** El flujo necesita esperas largas y exactly-once sobre acciones no idempotentes, lo que exige Standard en el padre; los pasos automatizados de alto volumen son idempotentes y caben en los 5 minutos de Express.
>
> El ahorro **depende del flujo concreto**: en el ejemplo de referencia, Standard puro con 17 transiciones cuesta 0,42 USD por 1.000 ejecuciones, Express puro 0,01 USD (98 %), y el anidado con padre de 8 transiciones 0,20 USD (**~52 %**). Arrancar un workflow anidado no tiene coste adicional. Calcule con las transiciones reales de su flujo; **no use la cifra de 72,5 % del spec original, que no está respaldada** ([20](20-fe-de-erratas-del-spec-original.md) §2).

Habilitación de auditoría del plano de datos, que **no está activa por defecto**:

```bash
# Eventos de datos de CloudTrail para el almacén de objetos y el de dominio
aws cloudtrail put-event-selectors \
  --trail-name "og-${OG_ENV}-trail" \
  --advanced-event-selectors '[
    {"Name":"DatosDeTenant","FieldSelectors":[
      {"Field":"eventCategory","Equals":["Data"]},
      {"Field":"resources.type","Equals":["AWS::S3::Object","AWS::DynamoDB::Table"]}
    ]}
  ]' \
  --profile "$OG_PROFILE" --region "$OG_REGION"
```

Sin esto **no hay traza de quién leyó datos de qué tenant**, que es un fallo de cumplimiento silencioso.

### 4.7 Declarado y hoy sin uso

Recursos que Terraform declara o que el repositorio conserva y que el código actual no usa. No se borran; queda pendiente la decisión del titular.

- Índice `GSI3-beacon` de la tabla `core`.
- Módulo de red (`aws_networking`): las funciones no se conectan a la VPC.
- Cliente de aplicación con SRP (`backend`): el disparador no emite token a ese flujo.
- Rol tenant-scoped (ABAC), sus políticas y el proveedor OIDC de IAM.
- `infra/terraform/policies/cognito-pre-token-generation.md`: describe el disparador V2.0.

## 5. Creación del primer tenant

El alta es una operación del paquete ([ADR-0020](adr/0020-alta-de-inquilinos-como-operacion-del-paquete.md)) que se ejecuta con `scripts/provision.py`. Reparto de responsabilidades:

| Elemento | Quién lo crea |
|---|---|
| Clientes de identidad y mapa cliente→inquilino | Terraform |
| Clave de API y plan de uso | Terraform (`aws_tenant_usage_plans`) |
| `OG_TENANT_IDS`, `OG_DEDICATED_KEY_TENANTS` y CMK dedicada | Terraform |
| Clave de cifrado por inquilino | La aplicación, en el primer uso ([ADR-0019](adr/0019-cifrado-de-campos-propio-en-aws.md)) |
| Configuración, concesiones, vínculos, catálogo, directorio y especificación | `scripts/provision.py onboard` |
| Especificación `GLOBAL` | `scripts/provision.py publish-global` |

**Rol del operador.** El alta la ejecutan **personas**, que asumen el rol `og-{env}-provisioning-operator`; no la ejecuta una cuenta de servicio. Terraform lo crea solo si `aws_provisioning_operator_principals` (vacía por defecto) nombra usuarios o roles de IAM de esas personas; rechaza `*`, la raíz o la cuenta entera, cualquier rol de la aplicación (nombre que empiece con `og-`) y, al planificar, los principales de otra cuenta que no figure en `aws_provisioning_operator_trusted_accounts` (vacía por defecto). El ARN sale en `aws_provisioning_operator_role_arn`. Cada persona necesita además `sts:AssumeRole` sobre él en su propia identidad. Ejecute `scripts/provision.py` con un perfil que asuma el rol (`role_arn` y `source_profile` en la configuración de la CLI, y `AWS_PROFILE`).

| Recurso | Acciones | Alcance |
|---|---|---|
| Tabla `core` | `GetItem`, `Query` | Toda la tabla |
| Tabla `core` | `PutItem` | Particiones `PLATFORM#TENANTS`, `PLATFORM#PROVISIONING` y `SPEC#*` |
| Tabla `core` | `PutItem` | Particiones `TENANT#*`, solo con los atributos `PK`, `SK`, `tenant_id`, `config`, `principal`, `actions`, `primary_provider` y `fallbacks`, y sin devolver el ítem anterior |
| Registro de capacidades | `Query`, `PutItem`, `UpdateItem` | Toda la tabla |
| Depósito de especificaciones | `ListBucket`, `GetObject`, `PutObject` | Solo ese depósito |
| Clave KMS de plataforma | `Decrypt`, `GenerateDataKey`, `DescribeKey` | Solo a través de DynamoDB y S3 |

No tiene `DeleteItem` ni `Scan`, y no escribe el mapa cliente→inquilino (`PLATFORM#CONFIG`), que escribe Terraform.

> ⚠️ **Riesgo residual.** El prefijo `TENANT#*` incluye las sesiones y la auditoría de todos los inquilinos, y IAM no filtra por la clave de ordenación. La condición de atributos ([`dynamodb:Attributes`](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/specifying-conditions.html), consultada el 23/12/2026) **impide falsificar una sesión** o un evento de auditoría, que necesitan otros atributos, pero **no impide sobrescribir** esos ítems o uno de configuración con uno que solo tenga los admitidos, lo que los destruye; y con este rol se pueden **leer** todos. Trátelo como acceso privilegiado: pocas personas, segundo factor y CloudTrail con eventos de datos (§4.6). **Sin verificar en una cuenta real** que estos permisos basten y que la condición se aplique a las escrituras transaccionales del alta.

**Segundo factor.** Por defecto la confianza exige `aws:MultiFactorAuthPresent` = `true` (`aws_provisioning_operator_require_mfa`); con un usuario de IAM, declare `mfa_serial` en el perfil de la CLI. Con acceso federado (IAM Identity Center u otro proveedor) esa clave [no viene en la sesión](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_condition-keys.html#condition-keys-multifactorauthpresent) (consultada el 23/12/2026) y nadie podría asumir el rol: ponga la variable en `false` y exija el segundo factor en el proveedor de identidad.

> **Decisión requerida: tier de aislamiento del tenant.** `standard` y `regulado` usan el pool compartido con clave propia; `premium`, `dedicated` o `dedicado` exigen además la CMK dedicada que declara Terraform. El tier no se cambia en caliente.

> **Decisión requerida: política de retención del tenant.** La fija el cliente (responsable del tratamiento), no usted. Obténgala por escrito antes del alta. La configuración se guarda, pero hoy ningún proceso la consume ([12](12-retencion-y-borrado.md) §7).

### 5.1 Documento de alta

```json
{
  "tenant_id": "acme",
  "config": {"jurisdiction": "BO", "tier": "standard"},
  "providers": [
    {"capability": "ocr.document.v1", "provider_id": "textract_ocr", "version": "1.0.0",
     "countries": ["BO"], "document_types": ["*"]}
  ]
}
```

`config` admite `jurisdiction`, `decision_issuer`, `thresholds`, `retention` y `tier`; los umbrales parciales se combinan con los predeterminados. `thresholds.require_mrz` (booleano, `true` por defecto) manda a revisión humana la sesión de un flujo con paso de MRZ sin lectura; un comercio que acepte documentos sin MRZ lo apaga con `"thresholds": {"require_mrz": false}`, el cambio queda en el registro del alta y, en un comercio existente, exige `--overwrite`. `retention` solo admite `inherits_from` (`jurisdiction`, `tenant` o `flow`), `min_years` (solo su valor por defecto, 5), `session_ttl_seconds`, `kyc_file_retention_days`, `biometric_retention_days` y `regulated_entity` (booleano). El plazo del expediente es el mayor entre el de la jurisdicción y `kyc_file_retention_days`; una jurisdicción sin ninguno de los dos se rechaza, y `regulated_entity: false` exige instrucción escrita del responsable ([12 §5.3](12-retencion-y-borrado.md); plazos sin verificar con asesoría legal). El orden de `providers` define la cadena de cada capacidad. El ejemplo muestra una sola capacidad: declare una por cada paso de la especificación.

### 5.2 Simular y aplicar

```bash
export OG_CLOUD_PROVIDER=aws OG_ENVIRONMENT="$OG_ENV" OG_SPECS_BUCKET="<depósito de especificaciones>"
# Nombre que el operador da a este destino (no el número de cuenta); --apply lo exige.
export OG_DESTINATION_NAME="<cliente>-$OG_ENV"

# Simula: muestra cambios, efecto en todos los inquilinos, umbrales efectivos y la huella.
python scripts/provision.py onboard --request alta.json --spec flujo.json \
  --requester-client "$OG_REQUESTER_CLIENT" --reviewer-client "$OG_REVIEWER_CLIENT"

# Aplica: recalcula y rechaza si algo cambió desde la simulación.
python scripts/provision.py onboard --request alta.json --spec flujo.json \
  --requester-client "$OG_REQUESTER_CLIENT" --reviewer-client "$OG_REVIEWER_CLIENT" \
  --apply --plan "<huella>" --actor "<quién aplica>"
```

Códigos de salida: 0 correcto, 1 bloqueado, 2 entrada inválida, 3 error del proveedor de nube.

La salida y la huella incluyen el destino (nube, región, tabla y `OG_DESTINATION_NAME`), de modo que una huella de `dev` no sirve en `prd` ni en otra cuenta con el mismo entorno y otro nombre declarado. Sin `OG_CLOUD_PROVIDER`, `--apply` se niega a ejecutar. `--actor` es declarativo: la identidad real es la del rol que ejecuta, que queda en CloudTrail. Antes de escribir se verifica el registro de cambios de la revisión vigente. La cadena completa se comprueba con `python scripts/provision.py verify-chain` (código 1 si algo no verifica). Un salto de numeración es siempre un problema: si se reconoció el borrado de un registro, `verify-chain` seguirá terminando en 1, aunque aplicar cambios no quede bloqueado. Si la aplicación se rechaza por ese registro, siga el procedimiento del [ADR-0020](adr/0020-alta-de-inquilinos-como-operacion-del-paquete.md) antes de usar `--acknowledge-chain-break "<motivo>"`.

- **Bloquea** solo lo que empeora: una sesión que deja de poder crearse, una ambigüedad nueva, capacidades faltantes adicionales, un cliente ajeno o ausente del mapa, o una especificación pedida que no sería ejecutable.
- **Bolivia:** si ampliar la cobertura dejaría a un inquilino `MIDDLEWARE` ejecutable allí, aunque sea por un corte a mitad, cambie antes el emisor (`--overwrite`, sin `providers` ni `--spec`).
- **Nunca** borra, ni reactiva un inquilino o un proveedor sin `--reactivate` o `--reactivate-provider`.
- Los principales que no figuran en el pedido (por ejemplo, un cliente rotado) conservan sus concesiones y se avisa; `--revoke-unlisted` los deja sin acciones.
- Cambiar un valor guardado exige `--overwrite`; reordenar o quitar proveedores, `--replace-binding CAPACIDAD`; un mismo cliente como solicitante y revisor, `--allow-dual-role`.
- **Corte a mitad:** las filas de catálogo pueden quedar escritas; vuelva a simular, que muestra solo lo que falta.
- **Reversión:** publique una versión superior de la especificación o suspenda al inquilino. Las versiones no se borran y las filas de catálogo quedan.
- **Suspender y dar de baja** ([ADR-0024](adr/0024-destruccion-automatica-de-la-clave-del-comercio.md)): `python scripts/provision.py suspend --tenant-id T --requester-client <id> --reviewer-client <id>` (con `--apply`, como el alta) cierra la API al inquilino; `onboard --reactivate` lo revierte. La baja se pide invocando `gdpr-purge` con `{"tenant_id": "T", "shred_tenant_key": true}`: la clave se destruye en un barrido posterior, pasadas 2 horas. **Es irreversible.** Mantenga al inquilino en `OG_TENANT_IDS`. Una invocación directa de `gdpr-purge` que deja alguna sesión sin purgar, o la baja sin completar, termina en error (`PurgeIncompleteError`): el mensaje lleva las cantidades y el registro, los identificadores de sesión. Un simulacro (`dry_run`) devuelve su informe y termina sin error aunque algo no se haya podido evaluar (va en `failed`); en el barrido solo termina en error si ningún inquilino produjo informe.
- **Instancias activas:** el registro de flujos se carga una vez por proceso. Después de publicar, renueve la función de la API.

### 5.3 Identidad del tenant

El token lleva `tenant_id` porque el disparador de pre-generación consulta el mapa cliente→inquilino que escribe Terraform; si el cliente no figura, no se emite token ([05 §3.1](05-multitenancy-y-aislamiento.md)). Quien pide altas no resuelve sus revisiones: son dos clientes distintos.

Terraform crea dos clientes `client_credentials` por cada entrada de `tenants`, el solicitante (pide altas) y el revisor (las resuelve), y escribe en la tabla `core` qué inquilino corresponde a cada uno; no se crean clientes ni ítems a mano. Los identificadores salen así:

```bash
terraform output aws_tenant_client_ids
```

Sin ese ítem, el disparador de pre-generación de token no emite token (falla cerrado). El token se pide al dominio de Cognito con el alcance `og-{env}-api/invoke`.

El autorizador se configura con `OG_COGNITO_USER_POOL_ID`, `OG_REGION` y, de forma opcional, `OG_COGNITO_ALLOWED_CLIENT_IDS` (identificadores separados por comas). Si la lista se define sin ningún elemento, la configuración es inválida y el autorizador deniega todo.

> **Riesgo de no definir la lista.** Sin `OG_COGNITO_ALLOWED_CLIENT_IDS` se acepta un token de **cualquier** cliente de aplicación del grupo de usuarios, incluido uno creado para otro fin. Siguen exigiéndose la firma, el claim `tenant_id` y los permisos del núcleo, pero la lista es la única que limita qué clientes pueden llamar a la API.

| Error frecuente | Causa | Qué hacer |
|---|---|---|
| No se emite token | Falta el ítem del mapa cliente → inquilino (cliente creado fuera de Terraform) | Crear el cliente con Terraform; no relajar el disparador |
| La API responde 401 o 403 con un token válido | El cliente no figura en `OG_COGNITO_ALLOWED_CLIENT_IDS` o falta la concesión del principal | Revisar la salida `aws_tenant_client_ids` y las concesiones |

### 5.2 Registro del tenant en el Registro de Capacidades

El paso 5 vincula qué capacidades puede usar el tenant y con qué proveedor. Es lo que después valida el compilador al publicar una especificación ([04 §6.1](04-motor-de-composicion.md)): una especificación que use una capacidad no vinculada **se rechaza en la publicación**, no en ejecución.

```bash
# Vínculos de capacidad del tenant, con proveedor primario y fallback
./scripts/bind_capabilities.sh \
  --env "$OG_ENV" --profile "$OG_PROFILE" --tenant "$OG_TENANT" \
  --file "config/tenants/$OG_TENANT/capabilities.yaml"

# Verificación: qué puede ejecutar realmente este tenant
aws dynamodb query \
  --table-name "og-$OG_ENV-core" \
  --key-condition-expression "PK = :pk AND begins_with(SK, :sk)" \
  --expression-attribute-values '{":pk":{"S":"TENANT#'"$OG_TENANT"'"},":sk":{"S":"CAP#"}}' \
  --profile "$OG_PROFILE" | jq -r '.Items[] | "\(.SK.S)  ->  \(.proveedor_primario.S)"'
```

**Resultado esperado:** una línea por capacidad vinculada, con su proveedor. Si aparece una capacidad en estado `planificada` ([04 §3.2](04-motor-de-composicion.md)), el vínculo es un error de configuración: el validador rechazará cualquier especificación que la use.

| Error frecuente | Causa | Qué hacer |
|---|---|---|
| `ValidationException` en la consulta | Se está consultando con credenciales tenant-scoped de **otro** tenant | Es el comportamiento correcto: `LeadingKeys` está haciendo su trabajo. Use el perfil de administración para inspeccionar |
| El vínculo se crea pero la especificación se rechaza | Rango de versión de la capacidad incompatible con el vinculado | Compare el rango de la especificación con la versión resuelta ([04 §3.3](04-motor-de-composicion.md)) |

## 6. Construcción y publicación de imágenes

```bash
export OG_ACCOUNT=$(aws sts get-caller-identity --profile "$OG_PROFILE" --query Account --output text)
export OG_ECR="${OG_ACCOUNT}.dkr.ecr.${OG_REGION}.amazonaws.com"

# 1. Autenticación (el token dura 12 h)
aws ecr get-login-password --region "$OG_REGION" --profile "$OG_PROFILE" \
  | docker login --username AWS --password-stdin "$OG_ECR"

# 2. Construcción, etiquetada por commit — nunca por 'latest'
export OG_TAG=$(git rev-parse --short HEAD)
docker build -f deploy/aws/Dockerfile.worker \
  --build-arg PY_VERSION=3.14 \
  -t "${OG_ECR}/og-${OG_ENV}-worker:${OG_TAG}" .

# 3. Publicación
docker push "${OG_ECR}/og-${OG_ENV}-worker:${OG_TAG}"

# 4. Escaneo — bloquear si hay crítico
aws ecr describe-image-scan-findings \
  --repository-name "og-${OG_ENV}-worker" \
  --image-id imageTag="$OG_TAG" \
  --profile "$OG_PROFILE" --region "$OG_REGION" \
  | jq '.imageScanFindings.findingSeverityCounts'

# 5. Actualización de la función
aws lambda update-function-code \
  --function-name "og-${OG_ENV}-step-worker-facematch" \
  --image-uri "${OG_ECR}/og-${OG_ENV}-worker:${OG_TAG}" \
  --profile "$OG_PROFILE" --region "$OG_REGION"
```

> **Decisión requerida: ¿imagen de contenedor o paquete comprimido?**
>
> | Opción | Límite | Cuándo |
> |---|---|---|
> | **Paquete** | 50 MB comprimido, **250 MB descomprimido** incluidas capas | Funciones ligeras: API, MRZ, purga |
> | **Imagen de contenedor** | **10 GB descomprimida** | Adaptadores con modelos o dependencias de visión |
>
> **Recomendación: mixta.** El adaptador de cotejo facial va en imagen; el resto, en paquete. Mezclar es más operación, pero el arranque en frío del paquete es mejor.

**Nunca `latest`.** Etiquete por commit. Una etiqueta móvil hace irreconstruible qué código produjo un veredicto, lo que rompe la trazabilidad regulatoria.

## 7. Carga de la primera especificación de flujo

La API no publica especificaciones: su rol tiene denegada la escritura de plataforma. Hay dos vías, ambas del operador:

```bash
# 1. Validar el documento (no escribe nada ni usa credenciales)
python scripts/validate_flow_spec.py flujo.json

# 2a. Para un solo inquilino: se publica junto con el alta (§5.2, --spec)
# 2b. Para todos (metadata.tenant = GLOBAL): simular y luego aplicar con la huella
python scripts/provision.py publish-global --spec flujo.json
python scripts/provision.py publish-global --spec flujo.json \
  --apply --plan "<huella>" --actor "<quién aplica>"
```

Una especificación `GLOBAL` puede cambiar el flujo de otro inquilino que sigue funcionando: la simulación muestra cada cambio con el valor anterior y el nuevo, y confirmar la huella es aceptarlos. Lo que deje a alguien sin servicio siempre se bloquea. Publicada una versión, es inmutable.

Toda llamada a la API salvo la de salud lleva, además del token, la clave de API del inquilino (`OG_API_KEY`, entregada por el operador) en la cabecera `x-api-key`.

## 8. Verificación de humo

```bash
export OG_API="https://${OG_API_HOST}"
export OG_TOKEN="${OG_TENANT_TOKEN}"

# 1. Salud (sin autenticación)
curl -sS "${OG_API}/v1/healthz" | jq .
# {"status":"ok"}

# 2. Fail-closed: sin token debe dar 401
curl -sS -o /dev/null -w '%{http_code}\n' "${OG_API}/v1/sessions"
# 401

# 3. Crear sesión
SESSION=$(curl -sS -X POST "${OG_API}/v1/sessions" \
  -H "Authorization: Bearer ${OG_TOKEN}" -H "x-api-key: ${OG_API_KEY}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: $(uuidgen)" \
  -d '{
        "country": "ES",
        "document_type": "PASAPORTE",
        "tier": "IAL2",
        "external_ref": "smoke-001"
      }')
echo "$SESSION" | jq .
SESSION_ID=$(echo "$SESSION" | jq -r .session_id)

# 4. Idempotencia: la misma clave debe devolver la MISMA sesión
# (repita el comando anterior con la misma Idempotency-Key y compare session_id)

# 5. Subir un artefacto con la URL prefirmada
UPLOAD_URL=$(echo "$SESSION" | jq -r '.upload_targets[] | select(.slot=="DOC_FRONT") | .url')
curl -sS -X PUT "$UPLOAD_URL" \
  --upload-file tests/fixtures/passport_front.jpg \
  -H "Content-Type: image/jpeg" \
  -H "If-None-Match: *" \
  -H "x-amz-server-side-encryption: aws:kms" \
  -H "x-amz-server-side-encryption-aws-kms-key-id: ${OG_STORAGE_KMS_KEY_ARN}" \
  -o /dev/null -w 'upload: %{http_code}\n'

# 6. Confirmar
curl -sS -X POST "${OG_API}/v1/sessions/${SESSION_ID}/artifacts" \
  -H "Authorization: Bearer ${OG_TOKEN}" -H "x-api-key: ${OG_API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"slot":"DOC_FRONT","object_key":"sessions/'"${SESSION_ID}"'/DOC_FRONT","sha256":"'"$(sha256sum tests/fixtures/passport_front.jpg | cut -d' ' -f1)"'"}' | jq .

# 7. Seguir el estado
watch -n 5 "curl -sS '${OG_API}/v1/sessions/${SESSION_ID}' \
  -H 'Authorization: Bearer ${OG_TOKEN}' -H 'x-api-key: ${OG_API_KEY}' | jq '{estado, pasos: [.pasos[] | {id, estado}]}'"

# 8. AISLAMIENTO: con el token del tenant B, la sesión del tenant A debe dar 404
curl -sS -o /dev/null -w 'aislamiento: %{http_code} (esperado 404)\n' \
  "${OG_API}/v1/sessions/${SESSION_ID}" \
  -H "Authorization: Bearer ${OG_OTHER_TENANT_TOKEN}" -H "x-api-key: ${OG_API_KEY}"
```

El paso 8 es el más importante de la verificación. **Debe devolver 404, no 403**: un 403 confirmaría al atacante que la sesión existe.

## 9. Checklist de "listo para producción"

### Seguridad e identidad

- [ ] El hook de token **falla cerrado**: un principal sin tenant no obtiene token (§4.4)
- [ ] La *trust policy* permite **ambas** acciones: `sts:AssumeRoleWithWebIdentity` **y** `sts:TagSession`
- [ ] La política ABAC usa `ForAllValues:` con `dynamodb:LeadingKeys`
- [ ] **Los cinco GSI tienen `TENANT#` en su partition key**
- [ ] Existe sentencia separada para `s3:ListBucket` con condición sobre `s3:prefix`
- [ ] `Deny` por región activo, con la lista de acciones globales exentas verificada
- [ ] `Deny` de transporte inseguro activo
- [ ] Suite de aislamiento A-01…A-18 ejecutada **contra este entorno**, no solo en CI
- [ ] Ningún secreto en el repositorio; escaneo de secretos activo en CI

### Criptografía

- [ ] Rotación automática activa en la CMK raíz
- [ ] Ventanas de destrucción configuradas y documentadas (7 / 30 días)
- [ ] **Longitudes de beacon registradas en un ADR** y verificadas contra el despliegue
- [ ] **Todos los beacons llevan el `tenant_id` en su campo virtual**
- [ ] Prueba de ida y vuelta con contexto de cifrado desalineado: **falla**
- [ ] Caché de material criptográfico con carga atómica verificada bajo carga (escenario C-4)
- [ ] `crypto.unique_data_keys_ratio` por debajo de 0,05 en la prueba de carga
- [ ] **No se usa `CachingCryptoMaterialsManager`**; se usa hierarchical keyring

### Datos y retención

- [ ] Object Lock en modo de cumplimiento en los buckets de evidencia y auditoría
- [ ] Recuperación a un punto en el tiempo activa en la tabla de dominio
- [ ] Ciclos de vida configurados por clase de dato
- [ ] Política de retención del tenant **obtenida por escrito** y validada
- [ ] Endpoint de fin de relación probado
- [ ] Simulacro de purga ejecutado en preproducción, con verificación de indescifrabilidad

### Orquestación

- [ ] Todo Task con token de espera tiene `TimeoutSeconds` explícito
- [ ] Estimación de eventos de historial por debajo del 60 % de **25.000**
- [ ] Patrón de continuación probado
- [ ] *Reaper* de bloqueos huérfanos activo y verificado
- [ ] Endpoint de callback: firma verificada, frescura verificada, **repetición rechazada**

### Observabilidad

- [ ] Eventos de datos de CloudTrail habilitados sobre el almacén de objetos y el de dominio
- [ ] Prueba A-18 (sin PII en telemetría) en verde, y detector continuo activo
- [ ] Alarmas configuradas para los seis runbooks de [13](13-observabilidad-y-sre.md) §5.2
- [ ] `crypto.decrypt_failures_by_context` con alarma en **cualquier valor > 0** (esa métrica no existe; `aws_observability` crea la alarma sobre la señal `decryption_failed` de los registros: comprobar que dispara y que hay un destinatario confirmado)
- [ ] Cuadro de mando de SLI/SLO publicado; presupuesto de error calculado
- [ ] Prueba sintética diaria de la suite de aislamiento en producción

### Cumplimiento

- [ ] DPA firmado con el tenant
- [ ] Registro de subencargados publicado
- [ ] Paquete de asistencia para la DPIA disponible
- [ ] Región coherente con la jurisdicción del tenant
- [ ] Proveedor de liveness **certificado** y su ficha de evaluación completa
- [ ] `emisor_del_veredicto` coherente con las jurisdicciones de la especificación

### Operación

- [ ] Runbooks accesibles al equipo de guardia
- [ ] Escenarios de carga C-1 a C-9 ejecutados, con resultados documentados
- [ ] `quota.headroom` por encima del 40 % en todas las cuotas vigiladas
- [ ] Procedimiento de conmutación de región probado, con la limitación de sesiones en vuelo documentada
- [ ] Imágenes etiquetadas por commit, nunca `latest`
- [ ] Escaneo de imágenes sin hallazgos críticos

## 10. Solución de problemas comunes

| Síntoma | Causa probable | Diagnóstico | Solución |
|---|---|---|---|
| `AccessDeniedException` en toda operación de datos | Rol asumido **sin session tags** | `aws sts get-caller-identity` y verificar los tags de la sesión | Falta `sts:TagSession` en la *trust policy*. Es el fallo más frecuente y el menos intuitivo |
| `AccessDeniedException` solo en consultas a un GSI | El GSI no está en la política, o su clave no lleva `TENANT#` | Comparar el esquema del índice con la política | Corregir el índice (requiere recrearlo) |
| `AccessDeniedException` en `Decrypt`, con `Encrypt` funcionando | **Contexto de cifrado desalineado** entre cifrado y descifrado | Comparar el contexto en los eventos de CloudTrail de ambas operaciones | Revertir el cambio que alteró la construcción del contexto. **No** intentar descifrar con el contexto antiguo desde código nuevo |
| `ValidationException: Query condition missed key schema element` | Consulta a un GSI con la clave de la tabla base | Revisar el índice usado | Usar la clave correcta del índice |
| Errores de límite de tasa de `CreateGrant` | Grants creados en el camino de la petición | Buscar `CreateGrant` en el código de los workers | Moverlo al aprovisionamiento. La cuota es de 50 req/s |
| Latencia p95 alta y errática | Arranque en frío | `compute.cold_starts` | Concurrencia aprovisionada en la ruta síncrona; reducir dependencias |
| Ejecuciones abortadas por historial | Bucles o reintentos excesivos | Causa de la ejecución abortada | Patrón de continuación; revisar la estimación del compilador |
| Sesiones atascadas en un paso con espera | Webhook perdido | Registro de callbacks; `get_result(provider_ref)` | Consultar por la vía alternativa y señalar la saga. Runbook RB-05 |
| El webhook al requirente falla | Certificado, red o firma | Cola de fallidos | Verificar la clave de firma y la rotación con solapamiento |
| `ThrottlingException` intermitente en KMS | Caché de material no efectiva | `crypto.cache_hit_ratio` | Revisar el TTL y la carga atómica. Runbook RB-03 |
| El aislamiento funciona en `dev` y no en `prod` | Políticas divergentes entre entornos | Comparar políticas con el simulador de IAM | Aplicar el mismo módulo; investigar la desviación |
| Terraform quiere recrear la tabla | Cambio en el esquema de claves o en los índices | `terraform plan` con detalle | **Deténgase.** Recrear la tabla destruye los datos. Evalúe migración |
| Object Lock impide borrar en preproducción | Modo de cumplimiento activado por error | Configuración del bucket | En modo de cumplimiento **no hay solución**: hay que esperar al plazo. Por eso preproducción usa gobernanza |

---

## Referencias

- [`docs/referencias/aws-arquitecturas-de-referencia.md`](referencias/aws-arquitecturas-de-referencia.md) — patrones de multi-tenancy (hook de token, *trust policy*, `LeadingKeys` con `ForAllValues:`, GSI fuera del perímetro, prefijos de objeto, grants con contexto de cifrado); cuotas verificadas de Lambda (**128 MB–10.240 MB**, 250 MB descomprimido, 10 GB de imagen, concurrencia), Step Functions (**25.000 eventos**, 1 año, 90 días, 256 KiB, definición de 1 MB), KMS (cuota compartida por región, `CreateGrant` a 50 req/s), y DB-ESDK (longitud de beacon en bits e inmutable, fórmulas de dimensionado).
- [03 — Modelo de dominio](03-modelo-de-dominio.md) · [05 — Multitenancy](05-multitenancy-y-aislamiento.md) · [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) · [12 — Retención y borrado](12-retencion-y-borrado.md) · [13 — Observabilidad](13-observabilidad-y-sre.md) · [17 — Despliegue GCP](17-guia-de-despliegue-gcp.md) · [20 — Fe de erratas](20-fe-de-erratas-del-spec-original.md)
