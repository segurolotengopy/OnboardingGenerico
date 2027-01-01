# 17 — Guía de despliegue en GCP

| Campo | Valor |
|---|---|
| **Estado** | Aprobado |
| **Versión** | 1.2.0 |
| **Última actualización** | 2026-12-23 |
| **Responsable** | SRE |
| **Audiencia** | SRE, ingeniería de plataforma |
| **Documentos relacionados** | [00 — Índice](00-indice.md) · [10 — Multinube](10-multicloud-aws-gcp.md) · [16 — Despliegue AWS](16-guia-de-despliegue-aws.md) · [05 — Multitenancy](05-multitenancy-y-aislamiento.md) |

**Resumen ejecutivo.** El equivalente para GCP, escrito como delta de la guía de AWS: sigue la misma estructura y detalla solo lo que difiere. Los apartados marcados 🔴 corresponden a brechas de paridad que **exigen trabajo adicional inexistente en AWS**: el aislamiento de tenant, el cifrado de campo sin DB-ESDK, la orquestación sin tier rápido y sin esperas largas nativas, y la auditoría del plano de datos, que está deshabilitada por defecto. Incluye las verificaciones de humo específicas de GCP, empezando por comprobar que un borrado es realmente un borrado.

> **Antes de empezar.** Esta guía sigue la misma estructura que la de AWS y **solo detalla lo que difiere**. La disposición real del IaC es `infra/terraform/envs/{dev,stg,prd}` con módulos en `infra/terraform/modules/gcp/*`; los `README.md` de cada módulo son la fuente autoritativa de sus variables y salidas. Lea primero [16](16-guia-de-despliegue-aws.md) para el procedimiento general. Los apartados marcados 🔴 corresponden a brechas de paridad que **exigen trabajo adicional** que no existe en AWS.

---

## 1. Resumen de lo que cambia

| Área | Diferencia | Trabajo adicional |
|---|---|---|
| **Aislamiento de tenant** | 🔴 No hay equivalente a la restricción de clave de partición en IAM | Sección §5. Es la diferencia estructural mayor |
| **Cifrado de campo** | 🔴 No existe la biblioteca de cifrado de base de datos | Sección §6 |
| **Orquestación** | 🔴 Sin tier rápido; callbacks de 12 h con un solo slot | Sección §8 |
| **Liveness** | 🔴 Sin servicio gestionado | Proveedor certificado (igual que en AWS por decisión) |
| **Autorización en el borde** | Sin autorizador de código arbitrario | La autorización ya vive en el núcleo: sin trabajo adicional |
| **Auditoría de plano de datos** | Deshabilitada por defecto | Sección §9 |
| **Configuración** | Sin almacén de parámetros separado | Sección §7 |
| **Modelo de IA** | Aceptación manual en el mercado, sin recurso de Terraform | Sección §4.6 |
| **Red** | Arranque en frío materialmente peor con red privada | Sección §3 |

## 2. Prerrequisitos y proyectos

### 2.1 Herramientas

| Herramienta | Versión mínima |
|---|---|
| Terraform u OpenTofu | 1.6 |
| `gcloud` | 480 |
| Docker | 24 |
| Python | 3.14 (3.11 en adelante admisible) |

```bash
gcloud version
gcloud auth login
gcloud auth application-default login
```

### 2.2 Topología de proyectos

```mermaid
graph TB
    ORG["Organización"]
    ORG --> FLD_SHARED["Carpeta compartida"]
    ORG --> FLD_PRD["Carpeta producción"]
    FLD_SHARED --> P_ART["og-shared-artifacts<br/>Artifact Registry, estado de Terraform"]
    FLD_SHARED --> P_SEC["og-security<br/>sumideros de logs, perímetros"]
    FLD_PRD --> P_EU["og-prd-eu<br/>célula UE"]
    FLD_PRD --> P_LA["og-prd-latam<br/>célula LATAM"]

    style P_EU fill:#132f4c,color:#fff
    style P_LA fill:#132f4c,color:#fff
```

> **Decisión requerida: ¿un proyecto por célula, o proyectos por tenant?**
>
> | Opción | Cuándo |
> |---|---|
> | **Proyecto por célula** | Caso general. Los tenants comparten proyecto, con aislamiento por aplicación y criptografía |
> | **Proyecto por tenant** | Tier `DEDICADO`. Es el **único** mecanismo de GCP que reproduce la propiedad de prevención en el plano de datos |
>
> **Recomendación: proyecto por célula**, con proyectos dedicados reservados a tenants que exijan aislamiento demostrable a nivel de plataforma. Requiere una fábrica de proyectos y Terraform generado; presupúntelo si lo va a ofrecer comercialmente.

> **Región: una sola, `us-central1`** (decisión del titular del 23/12/2026): llavero, Firestore y buckets.
>
> ⚠️ **Límite conocido.** Document AI usa por defecto la ubicación `us` y Claude en Vertex el punto de acceso `us`, la multirregión de Estados Unidos (decisión del titular del 23/12/2026, §4.6). «Una sola región» vale para los datos en reposo (base, depósitos y claves), no para el procesamiento de IA.

### 2.3 Habilitación de servicios

```bash
export OG_PROJECT=og-prd
export OG_REGION=us-central1
gcloud config set project "$OG_PROJECT"

gcloud services enable \
  run.googleapis.com \
  workflows.googleapis.com \
  cloudtasks.googleapis.com \
  firestore.googleapis.com \
  storage.googleapis.com \
  cloudkms.googleapis.com \
  iamcredentials.googleapis.com \
  pubsub.googleapis.com \
  cloudscheduler.googleapis.com \
  secretmanager.googleapis.com \
  artifactregistry.googleapis.com \
  documentai.googleapis.com \
  aiplatform.googleapis.com \
  apigateway.googleapis.com \
  identitytoolkit.googleapis.com \
  eventarc.googleapis.com \
  cloudtrace.googleapis.com \
  accesscontextmanager.googleapis.com \
  binaryauthorization.googleapis.com
```

> **Nota de nomenclatura.** La plataforma de IA fue renombrada, pero **el endpoint de API sigue siendo `aiplatform.googleapis.com`** y los recursos de Terraform conservan su prefijo anterior. **El puerto del núcleo no se acopla a ningún nombre comercial**: se llama `LlmPort`.

## 3. Red

```bash
cd infra/terraform/envs/prd
terraform apply -target=module.gcp_networking
```

> **Decisión requerida — con consecuencias de latencia reales: ¿egreso directo desde el servicio o conector gestionado?**
>
> | | Conector | Egreso directo |
> |---|---|---|
> | Infraestructura | Máquinas gestionadas que se pagan siempre | Sin recurso intermedio; **escala a cero** |
> | Coste | Fijo por instancia del conector | Solo tráfico |
> | **Instancias máximas** | Mayor | 🔴 **100–200 según región** |
> | Subred | `/28` dedicada | **`/26` o mayor** |
> | Rendimiento | Según el tamaño del conector | Hasta 1 Gbps por instancia |
>
> **El límite de 100–200 instancias con egreso directo es el que más probablemente le muerda.** Si necesita alta escala **y** red privada a la vez, tendrá que usar conectores (coste fijo) o repartir en varios servicios.

> ⚠️ **Advertencia de latencia que debe medir antes de comprometer un SLA.** Con red privada se documentan **retrasos de establecimiento de conexión de un minuto o más en el arranque de instancia**, y **arranques en frío de 30 segundos o más con traducción de direcciones**. Es materialmente peor que el equivalente de AWS. Para APIs síncronas con SLA de latencia, **mídalo en su región antes de decidir**.

**Dimensionado de subred:** en estado estable los servicios consumen el doble de direcciones IP que instancias en ejecución; los jobs consumen una por tarea más siete minutos de retención tras completarse. Un `/26` (64 direcciones) soporta unas 30 instancias. **Sobredimensione.**

### 3.1 Perímetro de servicio

Esta es una **ventaja de GCP sin equivalente en AWS** y forma parte de los controles compensatorios de la brecha de aislamiento:

```bash
terraform apply -target=module.gcp_networking   # incluye el perímetro de servicio
```

El perímetro contiene Firestore, el almacén de objetos, Cloud KMS y el servicio documental, de modo que una credencial robada no pueda exfiltrar datos fuera de él. **Adóptelo**: compensa parcialmente la brecha de §5 a nivel de proyecto.

## 4. Orden de aplicación de módulos

Mismo orden que en AWS, con estas diferencias:

| Módulo | Diferencia |
|---|---|
| `gcp_kms` | Cloud KMS con `destroy_scheduled_duration` explícito; **no hay keystore gestionada de branch keys**: se implementa sobre Firestore |
| `gcp_data` y `gcp_storage` | Firestore Native en colección plana; índices compuestos explícitos; políticas de TTL por grupo de colecciones; **desactivar el borrado reversible en los buckets** |
| `gcp_identity` | Identity Platform con multi-tenancy |
| `gcp_compute` | Servicios y jobs de Cloud Run, y el procesador documental |
| `gcp_orchestration` | Cloud Workflows + Cloud Tasks |
| `gcp_api` | API Gateway con validación declarativa de JWT |
| `gcp_observability` | 🔴 **Habilitación explícita de la auditoría del plano de datos** |
| `gcp_gdpr` | Purga, barrido programado y alarmas de cumplimiento |

**Estado del primer despliegue** (decisiones del titular del 23/12/2026):

- Todo en una sola región, `us-central1`: llavero, Firestore y buckets.
- Sin orquestador: `enable_saga = false`; no se crean el workflow, la suscripción push ni los disparadores.
- La recuperación a un punto en el tiempo de Firestore está apagada en los tres entornos: lo purgado desaparece de inmediato.
- Los barridos programados (retención y vencimiento) y el trigger de supresión están apagados (§15).
- Antes de desplegar, lea §14 (identidad, variables, claves y salud) y §15 (lo que todavía no funciona).

### 4.0 Estado de Terraform: en otro proyecto

El estado contiene identificadores y puede contener valores sensibles, y quien lo escriba decide qué aplica el siguiente despliegue. Su depósito vive en **un proyecto distinto** del que aloja el entorno (en la topología de §2.2, `og-shared-artifacts`), y **ninguna cuenta de ejecución del entorno** (API, purga, pasarela ni las de inquilino) recibe roles en ese proyecto ni sobre ese depósito. Un rol concedido en el proyecto del entorno, incluido el acceso a todos sus objetos de Storage, no lo alcanza.

El depósito se crea fuera de este árbol, antes de `terraform init`, con versionado, acceso uniforme, prevención de acceso público en modo `enforced` y CMEK, y con acceso solo para quien despliega (`backend.tf.example`, opción B). Crear ese proyecto requiere la autorización del titular al desplegar; hoy no hay estado real.

### 4.1 `gcp_kms` — claves

> **Decisión requerida: `destroy_scheduled_duration`.**
>
> El valor por defecto es **30 días**; el mínimo es de **24 horas** y el máximo de **120 días**. Se fija al crear la clave y no puede cambiarse después ([estados de las versiones de clave](https://docs.cloud.google.com/kms/docs/key-states), consultada el 01/01/2027). La organización puede forzar un mínimo con una restricción de política.
>
> **Diferencia con AWS:** AWS tiene un rango de 7 a 30 días con mínimo de 7. GCP permite ventanas más cortas, lo que sería una ventaja para el crypto-shredding, pero **el valor por defecto de 30 días es más conservador**.
>
> **Recomendación:** deje 30 días y comprometa el plazo de borrado de **35 días naturales** de [12](12-retencion-y-borrado.md) §6.5.

```hcl
resource "google_kms_crypto_key" "root" {
  name                       = "og-${var.env}-${var.region}-root"
  key_ring                   = google_kms_key_ring.main.id
  rotation_period            = "31536000s"   # 365 días (docs/06 §9)
  destroy_scheduled_duration = "2592000s"   # 30 días — se fija al crear la clave
  purpose                    = "ENCRYPT_DECRYPT"
}
```

> ⚠️ **El aprovisionamiento automático de claves gestionadas no cubre Firestore.** Soporta 27 servicios, incluidos el almacén de objetos, Cloud Run, Secret Manager y Artifact Registry, pero **Firestore no está en la lista**. Y aunque lo estuviera: **el cifrado gestionado a nivel de servicio no es cifrado de campo**. Si el requisito es que el operador de la plataforma no pueda leer datos de un tenant, necesita cifrado de aplicación (§6); el cifrado gestionado es defensa en profundidad adicional, no sustituto.

### 4.2 `gcp_data` y `gcp_storage` — Firestore y buckets

```bash
terraform apply -target=module.gcp_data -target=module.gcp_storage
```

Puntos específicos:

| Punto | Detalle |
|---|---|
| **Colección plana** | Identificadores de documento compuestos `TENANT#<tid>__SESSION#<sid>`; las consultas de rango sobre el nombre reproducen la búsqueda por prefijo |
| **Sin subcolecciones bajo la sesión** | 🔴 **El TTL no borra subcolecciones**: quedarían huérfanas |
| **Índices compuestos explícitos** | Hay que replicar los campos de índice como campos del documento |
| **Desactivar la indexación de campos no consultados** | El límite de **40.000 entradas de índice por documento** se alcanza antes que el de tamaño con mapas anidados grandes |
| **TTL** | Un solo campo TTL por grupo de colecciones; máximo 1.000 configuraciones a nivel de campo. Se usa **solo** para artefactos efímeros y claves de idempotencia |

> 🔴 **Decisión requerida: desactivar el borrado reversible de los buckets.**
>
> **El borrado reversible está activo por defecto y retiene los objetos borrados 7 días.** Para el derecho de supresión, esto significa que un borrado **no es un borrado**. **S3 no tiene este comportamiento por defecto**, así que es un olvido fácil al portar.
>
> Debe desactivarlo explícitamente o documentar la ventana en su política de privacidad.

```hcl
resource "google_storage_bucket" "artifacts" {
  name     = "og-${var.env}-artifacts"
  location = var.region

  soft_delete_policy {
    retention_duration_seconds = 0   # DESACTIVADO — un borrado es un borrado
  }

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning { enabled = true }
  encryption { default_kms_key_name = google_kms_crypto_key.root.id }
}
```

Verificación tras aplicar:

```bash
gcloud storage buckets describe "gs://og-${OG_ENV}-artifacts" \
  --format="json(soft_delete_policy, versioning, encryption)"
```

**El equivalente del bloqueo de objetos** es la política de retención del bucket con bloqueo (`retention_policy` con `is_locked = true`) para los buckets de evidencia y auditoría.

**Dos bases de Firestore** ([ADR-0023](adr/0023-segunda-base-de-firestore-para-la-plataforma-en-google.md)). `gcp_data` crea la base de operación (`og-{env}-shared`) y, después, la de plataforma (`og-{env}-platform`), con la misma ubicación, CMEK, protección contra borrado y sin recuperación a un punto en el tiempo. La API y la purga tienen `roles/datastore.user` solo sobre la de operación y `roles/datastore.viewer` solo sobre la de plataforma, con la condición `resource.name == 'projects/<proyecto>/databases/<base>'`. Esa forma de la condición es la de la [documentación oficial](https://cloud.google.com/firestore/native/docs/manage-databases#configure_per-database_access_permissions) (consultada el 23/12/2026), que la muestra con `roles/datastore.user`; con `roles/datastore.viewer` y con las identidades reales **no está verificada en un proyecto real**. No conceda ningún rol de Firestore sin condición: alcanzaría ambas bases. La consola de Google no aplica estas condiciones.

### 4.3 `gcp_identity`

> **Decisión requerida: instrumento de facturación en Identity Platform.**
>
> ⚠️ **Con instrumento de facturación los tenants son ilimitados; sin él, solo 2 tenants por proyecto.** Es un límite que sorprende en pruebas de concepto y bloquea la demostración.
>
> Límites de tasa relevantes: 45.000 inicios de sesión por minuto con token personalizado, 18.000 intercambios de token por minuto, y **creación de cuentas limitada a 100 por hora y por dirección IP**.

**Diferencia con AWS que afecta al código:** los claims personalizados se establecen mediante la API de gestión de usuarios, no con el mecanismo de grupos de Cognito. **El puerto debe normalizar a un `TenantContext` propio**, que es lo que ya hace por diseño. Nótese que Identity Platform no soporta funciones de bloqueo por tenant, por lo que el equivalente al hook de generación de token **vive en el servicio de Cloud Run**, no en el proveedor de identidad — lo que hace aún más crítica la verificación fail-closed en el núcleo.

**Permisos de IA de la cuenta de la API.** Recibe `roles/documentai.apiUser` y un rol propio de proyecto (`og_{env}_vertex_predict`) con el único permiso `aiplatform.endpoints.predict`, el que exige [`publishers.models.rawPredict`](https://docs.cloud.google.com/vertex-ai/docs/reference/rest/v1/projects.locations.publishers.models/rawPredict). Ningún rol predefinido de Vertex AI. **Sin verificar en un proyecto real que el permiso único baste.**

### 4.4 `gcp_compute` — Cloud Run

> **Decisión requerida: dimensionado.**
>
> **Cloud Run es superior a la alternativa serverless de AWS en recursos**: hasta **32 GiB y 8 vCPU** por instancia, **60 minutos** de timeout en servicios y **168 horas** en jobs, GPU disponible, y **sin límite documentado de tamaño de imagen**.
>
> Pero hay tres diferencias que cambian el código, no solo la configuración:
>
> | Diferencia | Consecuencia |
> |---|---|
> | **Relación CPU↔memoria obligatoria** | 1 vCPU hasta 4 GiB; 4 vCPU de 2 a 16 GiB; **8 vCPU de 4 a 32 GiB**. No hay asignación proporcional automática |
> | **El sistema de archivos escribible es tmpfs y consume memoria** | Un adaptador portado que use archivos temporales asumiendo disco **reduce la memoria disponible para el modelo**. Alternativas: montaje de volumen de almacenamiento de objetos, o sistema de archivos en red |
> | **Concurrencia de hasta 1.000 peticiones por instancia** | Cambia el modelo de ejecución. Para inferencia pesada, **fije la concurrencia entre 1 y 4** o saturará la CPU. Y el `TenantContext` **nunca** puede vivir en estado implícito por hilo |

Dimensionado inicial:

| Servicio | vCPU | Memoria | Concurrencia | Instancias mínimas |
|---|---|---|---|---|
| `og-{env}-api` | 2 | 2 GiB | 80 | **1** (evita el arranque en frío) |
| `og-{env}-worker-ocr` | 2 | 4 GiB | 20 | 0 |
| `og-{env}-worker-extraction` | 2 | 4 GiB | 20 | 0 |
| `og-{env}-worker-facematch` | 8 | 16 GiB (+GPU) | **2** | **1** |
| `og-{env}-review` | 2 | 2 GiB | 80 | 1 |
| `og-{env}-purge` (job) | 4 | 8 GiB | — | — |

> **Decisión requerida: ¿GPU para el cotejo facial?**
>
> Disponibilidad y requisitos:
>
> | GPU | VRAM | CPU mínima | Memoria mínima |
> |---|---|---|---|
> | L4 | 24 GB | 4 | 16 GiB (32 recomendado) |
> | Generación superior | 96 GB | 20 | 80 GiB |
>
> - Cuota inicial automática: **3 unidades L4** o **3.000 miliGPU** por proyecto; más requiere solicitud.
> - **Arranque en frío con GPU de aproximadamente 5 segundos** (controladores preinstalados) — competitivo.
> - **Una GPU por instancia**, con facturación por instancia.
>
> <!-- PENDIENTE DE VERIFICAR: la investigación de referencia detectó una inconsistencia documental — el requisito de 80 GiB de memoria de la GPU superior contradice el máximo documentado de 32 GiB por instancia. No se pudo reconciliar. Verifíquelo antes de dimensionar sobre esa GPU. -->
>
> **Recomendación: L4 si el volumen lo justifica.** Con volumen bajo, la CPU basta y evita la cuota y el coste de instancia mínima con GPU.

**El modelo se hornea en la imagen**, no se descarga en el arranque. La ausencia de límite de tamaño de imagen es una ventaja real frente a los 10 GB de la alternativa.

### 4.5 `gcp_orchestration`

Ver §8 para el detalle. Aquí lo esencial de la configuración:

```bash
terraform apply -target=module.gcp_orchestration
```

Se crean: el workflow padre, las colas de tareas para el trabajo asíncrono, y los disparadores de eventos.

### 4.6 🔴 Paso manual: aceptación del modelo de IA

> **Decisión requerida — Y ES UN PASO MANUAL SIN RECURSO DE TERRAFORM.**
>
> Activar el modelo de lenguaje en el catálogo de modelos **requiere aceptar un acuerdo en el mercado de la plataforma**. **No hay recurso de Terraform que lo haga.** Es un paso manual que debe quedar documentado en el runbook de arranque y ejecutarse **antes** del primer despliegue funcional, o los pasos de extracción fallarán con un error de permisos poco informativo.

**Antes del primer despliegue**, elija un modelo que se ofrezca en el punto de acceso configurado, acepte su acuerdo y compruebe en la consola del catálogo de modelos que está habilitado y con cuota. El identificador es configuración (`gcp_vertex_model_id` → `OG_VERTEX_MODEL_ID`) y no tiene valor por defecto. Terraform rechaza el plan si falta para el servicio que publica la pasarela. La aplicación arranca sin él y los trabajos de purga y vencimiento funcionan; el envío de un documento falla con `OG_CONFIGURATION` y no se aprueba nada. Lo mismo ocurre con un `OG_VERTEX_LOCATION` mal formado.

El punto de acceso es `gcp_vertex_location` → `OG_VERTEX_LOCATION`:

| Valor | Dónde puede procesarse la imagen del documento |
|---|---|
| `us` (por defecto; **decisión vigente**) | Regiones de Estados Unidos |
| `eu` | Regiones de la Unión Europea |
| `global` | Cualquier región, **también fuera de Estados Unidos** |
| Una región (`us-east5`, …) | Solo esa región |

Según la [documentación de Claude en Google Cloud](https://platform.claude.com/docs/en/build-with-claude/claude-on-vertex-ai), consultada el 23/12/2026, los puntos de acceso regionales solo sirven Claude Sonnet 4.6 y anteriores, y la multirregión y las regiones cuestan un 10 % más que `global` desde Claude 4.5. En las [páginas de modelos de Google](https://docs.cloud.google.com/gemini/platform/models/partner-models/claude), consultadas el mismo día, `us-central1` **no** figura entre las regiones de Claude Sonnet 4.6 (`us-east5`, `europe-west1`, `asia-southeast1` y `global`), y Claude Sonnet 4.5 figura como retirado el 8/12/2026. Vuelva a comprobarlo: la disponibilidad cambia.

Notas de configuración:

- **Imagen:** JPEG o PNG de hasta 5 MB, el [límite que documenta Google](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/partner-models/claude/use-claude) (Anthropic documenta 10 MB en base64; se usa el menor). El sistema admite subidas de hasta 12 MB (`OG_MAX_ARTIFACT_BYTES`): una foto mayor de 5 MB se reduce (lado mayor y calidad JPEG, con la orientación EXIF aplicada) solo para enviarla al modelo; el objeto guardado, el OCR y el control del retrato usan el original. Requiere OpenCV, que la imagen de la API instala. Una imagen de menos de 5 MB cuyo lado mayor pase de 8000 píxeles también se reduce, como en AWS; toda imagen pasa antes por la lectura de cabecera, que rechaza los PNG mal formados o animados y los JPEG con demasiadas pasadas o marcadores.
- **Herramienta:** `tool_choice` va en `auto`, con la instrucción de usar la herramienta, porque la [documentación de Anthropic](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools), consultada el 23/12/2026, indica que forzarla da error 400 en Claude Fable 5.1 y 5.2, Mythos 5.1 y 5.2, Opus 5.5 y 5.6 y Sonnet 5.5 y 5.6. Una respuesta sin la llamada, o que no cumpla el esquema, da `OG_PROVIDER_CONTRACT` y nunca aprueba. Con `auto` el modelo puede contestar sin llamarla: mida esa frecuencia con el modelo elegido.
- **Límite del cruce con el OCR:** un texto que un atacante imprima en el documento respalda un campo, igual que en AWS. Con una MRZ que discrepa, el caso va a revisión. Si el flujo declara el paso de MRZ y no hay lectura, también va a revisión, salvo que el inquilino tenga `require_mrz: false` ([16 §5.1](16-guia-de-despliegue-aws.md)); sin paso de MRZ, o con la opción apagada y sin MRZ, no hay otro control automático.
- **Payload máximo: 30 MB** por petición.
- **Retención cero de datos** disponible en algunos modelos: relevante para el análisis de subencargados del DPA.
- Los mínimos de tokens de caché son **los mismos que en la otra nube**, así que el portaje no cambia los umbrales ([08](08-ia-y-extraccion-semantica.md) §5.2).

### 4.7 Servicio documental (dentro de `gcp_compute`)

```bash
terraform apply -target=module.gcp_compute   # incluye el procesador documental
```

> ⚠️ **Use solo el procesador de OCR genérico.** Los procesadores de identidad **cubren esencialmente Estados Unidos** y no sirven para LATAM ni para Europa. Además, hay procesadores de identidad heredados que se apagaron el **30 de junio de 2026**.
>
> **El procesador está regionalizado** (`us`, `eu`, `asia`) y la región va en su nombre. **Para residencia de datos en la UE, fíjela explícitamente.** Límites: OCR en línea hasta 15 páginas, por lotes hasta 500. **Diseñe el uso como asíncrono.**

## 5. 🔴 Aislamiento de tenant: el trabajo adicional

Este es el apartado que no tiene equivalente en la guía de AWS, y el motivo por el que un despliegue en GCP requiere verificación adicional.

### 5.1 Lo que NO puede hacer

**No existe equivalente a la restricción de clave de partición en IAM.** Ninguno de los atributos de condición de IAM permite condicionar sobre el prefijo de una clave de fila o el identificador de un documento, y Firestore no expone condiciones a nivel de documento.

**Las reglas de seguridad de Firestore no le sirven.** Las bibliotecas de servidor las eluden por completo y se autentican con credenciales de aplicación por defecto. Protegen SDK de cliente móvil y web, no un backend.

**Consecuencia sin adornos: si el proceso tiene la cuenta de servicio de Firestore, puede leer todos los tenants. La barrera es el código.**

### 5.2 Los cuatro controles compensatorios, y cómo verificarlos

| # | Control | Verificación tras el despliegue |
|---|---|---|
| **C1** | Repositorio único con alcance de tenant | Ejecute la prueba de arquitectura A-11: la importación del cliente de Firestore fuera del adaptador debe fallar |
| **C2** | **Cifrado de sobre por tenant con `tenant_id` como Associated Data** | Ejecute A-06: descifrar un blob del tenant A con material de B **debe fallar**. **Es el control determinante** |
| **C3** | Base de datos o proyecto dedicado para tenants de alto valor | Solo para tier `DEDICADO`; tope de **100 bases de datos por proyecto** |
| **C4** | Auditoría del plano de datos con alerta de desalineación | §9 |

⚠️ **No disponible:** no existe un comando que verifique C2 contra un proyecto desplegado. Lo que hay son pruebas locales con dobles, que no sustituyen esa verificación:

```bash
# Verificación de C2 en local: una clave copiada a otro tenant no abre
python -m pytest tests/unit/test_gcp_field_crypto.py
```

### 5.3 Identidad federada con atributo de tenant

El análogo más cercano a las etiquetas de sesión: la federación de identidad de carga de trabajo mapea claims del token externo a hasta **50 atributos personalizados** y concede roles a conjuntos de principales por atributo.

**Lo que consigue:** gobierna a qué **recursos de GCP** puede acceder la identidad.
**Lo que NO consigue:** no gobierna **filas dentro de una base de datos**.

Es útil para el tier `DEDICADO` (una base de datos o proyecto por tenant) y para el acceso de CI, no para el aislamiento en el plano de datos del caso general.

### 5.4 Lo que debe decirle al cliente

Formulación que se sostiene en una auditoría:

> *"El aislamiento se aplica en tres niveles: la aplicación garantiza el alcance por construcción, verificado con pruebas automatizadas; la criptografía garantiza que un texto cifrado de otro tenant es indescifrable con su clave, incluso si un error de aplicación lo devolviera; y la auditoría detecta cualquier acceso desalineado. Lo que GCP no ofrece, y AWS sí, es una barrera en el plano de datos aplicada por el proveedor de nube que rechace la consulta antes de ejecutarla. Para tenants que requieran esa propiedad, ofrecemos base de datos o proyecto dedicado."*

La formulación que **no** se sostiene es "está aislado igual que en AWS".

## 6. 🔴 Cifrado de campo

Google usa **el mismo cifrador que AWS** ([ADR-0022](adr/0022-cifrado-de-campos-propio-en-google.md)): AES-256-GCM campo a campo, firma del registro y `tenant_id` como dato asociado, formato `og-aead-v1`. Ya no se usa Tink.

| Pieza | Cómo está resuelta |
|---|---|
| **Clave del inquilino** | Versionada en `tenants/{t}/keys`, envuelta por `cryptoKeys/tenant-<t>` de Cloud KMS |
| **Llave de KMS** | **Una por inquilino, en todos los planes** (decisión del titular del 23/12/2026; en AWS solo el plan dedicado) |
| **Caché de material** | La del núcleo, con carga atómica: 300 s como máximo, 60 s en el plan dedicado |
| **Destrucción** | Lápida en Firestore, borrado de las versiones y destrucción programada en KMS |

Coste de las llaves: Google publica unos USD 0,06 al mes por versión de clave de software, más las operaciones ([precios de Cloud KMS](https://cloud.google.com/kms/pricing), consultado el 23/12/2026).

## 7. Secretos y configuración

> 🔴 **No hay almacén de parámetros separado.** Todo va a Secret Manager, todo se cobra, y el límite de **600 lecturas por minuto a nivel de proyecto** lo hace inadecuado como almacén de configuración.
>
> **Decisión requerida: dónde vive la configuración no sensible.**
>
> | Opción | Cuándo |
> |---|---|
> | **Variables de entorno inyectadas por Terraform** | Configuración estática por entorno. **Recomendado** |
> | **Documento de configuración con caché en proceso** | Configuración que cambia sin desplegar |
> | Secret Manager | **No.** El límite de lecturas es un cuello de botella real |

Límites de Secret Manager: **64 KiB** por versión; `AccessSecretVersion` a 90.000 por minuto y proyecto; **lecturas y escrituras a 600 por minuto y proyecto**; 50 alias por secreto.

> ⚠️ **La rotación no es gestionada.** Solo hay **notificaciones de rotación** por mensajería; **el rotador lo escribe usted**. Es una diferencia de esfuerzo significativa respecto de AWS, donde existen funciones de rotación provistas para servicios gestionados.

**Fije la versión del secreto en producción.** Referenciar la versión más reciente provoca cambios no auditados en el comportamiento.

Los secretos regionales son útiles para residencia de datos en la UE.

## 8. 🔴 Orquestación: el trabajo adicional

### 8.1 Sin tier rápido

No existe un equivalente al tier de baja latencia. El sub-flujo automatizado se implementa como **orquestación en proceso dentro del servicio de Cloud Run**, con la cola de tareas para los pasos que requieren reintento con espera prolongada.

Se pierde la visibilidad por estado; se compensa con un span de traza por paso ([13](13-observabilidad-y-sre.md) §3.3).

Límites de la cola de tareas: tarea de **1 MiB**; despacho de **500 tareas por segundo y cola**; programación hasta **30 días** en el futuro; retención **31 días**; deduplicación hasta 24 h; 1.000 colas por región; **deadline HTTP de 10 minutos por defecto y 30 minutos máximo**.

### 8.2 Esperas largas: el patrón obligatorio

> 🔴 **Los callbacks nativos NO sirven para revisión humana.** Tres limitaciones:
> 1. **Timeout por defecto de 43.200 s (12 h)**. Una revisión que cruce un fin de semana no cabe.
> 2. **Un solo slot pendiente por endpoint**: un segundo callback recibe **HTTP 429**.
> 3. **Sin heartbeat.**
>
> Cuota adicional: 1.500 peticiones de callback por minuto y ubicación.

**Patrón obligatorio: persistir, terminar y relanzar.**

```mermaid
sequenceDiagram
    participant WF as Workflow (ejecución N)
    participant FS as Firestore
    participant CR as review-service
    participant WF2 as Workflow (ejecución N+1)

    WF->>FS: persistir estado de continuación
    WF->>CR: crear caso con correlation_id
    WF->>WF: terminar con estado SUSPENDED
    Note over WF,FS: Sin ejecución viva. Sin techo de 12 h,<br/>sin slot ocupado, sin coste de espera.
    CR->>FS: resolución del revisor (transacción con marca de consumo)
    CR->>WF2: executions.run con el estado + la decisión
    WF2->>WF2: reanudar desde el paso guardado
```

Beneficio colateral: **el mismo patrón resuelve el límite de eventos de historial en AWS**, así que la lógica de continuación es compartida por ambos adaptadores.

### 8.3 Límites que el compilador debe respetar

| Límite | Valor | Verificación |
|---|---|---|
| **Datos acumulados por ejecución** | **512 KB** | 🔴 El límite dominante. Solo punteros, y liberar variables tras su último uso |
| Respuesta HTTP | 2 MB | Los workers devuelven referencias |
| **Ramas por paso paralelo** | **10** | Fan-out en olas si el DAG tiene más |
| Anidamiento paralelo | 2 niveles | |
| Longitud de expresión | **400 caracteres** | Partición automática en pasos de asignación |
| Tamaño del código fuente | 128 KB | Umbral de partición del workflow |
| Ejecuciones concurrentes | 10.000 por región y proyecto | |
| Retención de ejecuciones | 90 días | Insuficiente para trazabilidad regulatoria: el expediente vive en el log de auditoría |

## 9. 🔴 Auditoría del plano de datos

> 🔴 **Los registros de acceso a datos están deshabilitados por defecto** (excepto para el almacén analítico). Si no los habilita explícitamente sobre Firestore, el almacén de objetos y Cloud KMS, **no tiene traza de quién leyó datos de qué tenant**. Es un fallo de cumplimiento silencioso, y es el control detectivo que compensa parcialmente la brecha de §5.

```hcl
resource "google_project_iam_audit_config" "firestore" {
  project = var.project_id
  service = "firestore.googleapis.com"
  audit_log_config { log_type = "DATA_READ" }
  audit_log_config { log_type = "DATA_WRITE" }
}

resource "google_project_iam_audit_config" "storage" {
  project = var.project_id
  service = "storage.googleapis.com"
  audit_log_config { log_type = "DATA_READ" }
  audit_log_config { log_type = "DATA_WRITE" }
}

resource "google_project_iam_audit_config" "kms" {
  project = var.project_id
  service = "cloudkms.googleapis.com"
  audit_log_config { log_type = "DATA_READ" }
}
```

Verificación:

```bash
gcloud projects get-iam-policy "$OG_PROJECT" --format=json \
  | jq '.auditConfigs[] | {service, types: [.auditLogConfigs[].logType]}'
```

> ⚠️ **El coste puede ser significativo** en un middleware de alto volumen. Use filtros de exclusión para reducir ruido, pero **nunca excluya accesos a datos de tenant**.

**Ventaja de GCP:** la retención del bucket de logs requerido es de **400 días y no es configurable**, lo que **supera** los 90 días del historial de eventos de la alternativa de AWS, donde plazos mayores exigen exportación explícita.

**Alerta obligatoria:** accesos cuyo `tenant_id` en la ruta del documento no coincida con el del token. Es detección, no prevención — dígalo así.

## 10. Publicación de imágenes

```bash
export OG_AR="${OG_REGION}-docker.pkg.dev/${OG_PROJECT}/og-${OG_ENV}"

gcloud auth configure-docker "${OG_REGION}-docker.pkg.dev"

export OG_TAG=$(git rev-parse --short HEAD)
docker build -f deploy/gcp/Dockerfile.worker -t "${OG_AR}/worker:${OG_TAG}" .
docker push "${OG_AR}/worker:${OG_TAG}"

gcloud run services update "og-${OG_ENV}-worker-facematch" \
  --image "${OG_AR}/worker:${OG_TAG}" \
  --region "$OG_REGION"
```

Diferencias respecto de AWS:

| Aspecto | Diferencia |
|---|---|
| **Nomenclatura** | `<region>-docker.pkg.dev/<project>/<repo>/<image>:<tag>` — hay un nivel jerárquico extra (repositorio → imagen) que no existe en ECR. **Parametrice la URI en el módulo, no la construya en el código** |
| **Autenticación en CI** | Use federación de identidad de carga de trabajo desde el sistema de CI, **no claves de cuenta de servicio** |
| **Ventajas** | Multiformato (contenedores, paquetes de varios lenguajes) en un solo servicio; repositorios remotos con caché y virtuales; políticas de limpieza declarativas |

> **Decisión requerida: ¿autorización binaria?**
>
> **Recomendación: sí en producción.** Permite exigir imágenes **firmadas y atestadas** antes de desplegar en Cloud Run, y es más maduro que el equivalente de AWS. Para un middleware de eKYC merece la pena adoptarlo.

## 11. Verificación de humo

Idéntica a la de [16](16-guia-de-despliegue-aws.md) §8, con dos verificaciones adicionales específicas de GCP:

```bash
# GCP-1: el borrado reversible está desactivado
gcloud storage buckets describe "gs://og-${OG_ENV}-artifacts" \
  --format='value(soft_delete_policy.retentionDurationSeconds)'
# Esperado: 0 (o vacío). Cualquier otro valor significa que un borrado NO es un borrado.

# GCP-2: la auditoría del plano de datos está activa
gcloud projects get-iam-policy "$OG_PROJECT" --format=json \
  | jq -e '.auditConfigs[] | select(.service=="firestore.googleapis.com")' >/dev/null \
  && echo "OK: auditoria de Firestore activa" \
  || echo "FALLO: sin traza de acceso a datos"

# GCP-3: aislamiento criptográfico (el control determinante): NO DISPONIBLE contra un proyecto
# desplegado. Solo hay pruebas locales con dobles (§5.2).
```

## 12. Checklist adicional de "listo para producción" en GCP

Además del checklist completo de [16](16-guia-de-despliegue-aws.md) §9:

- [ ] 🔴 **Borrado reversible desactivado** en todos los buckets de datos personales
- [ ] 🔴 **Auditoría del plano de datos habilitada** sobre Firestore, almacén de objetos y KMS
- [ ] 🔴 **Alerta de desalineación tenant/token** configurada
- [ ] 🔴 **Prueba A-06 (aislamiento criptográfico) en verde**: es el control que sustituye a la barrera de plataforma
- [ ] 🔴 **Prueba A-11 (arquitectura)**: el cliente de Firestore no se importa fuera del adaptador
- [ ] 🔴 **Rendimiento criptográfico verificado**: `kms_calls_per_operation` < 0,05 con caché de carga atómica
- [ ] 🔴 **Longitud del índice determinista en un ADR** y verificada por prueba
- [ ] **Modelo de IA aceptado en el mercado** (paso manual)
- [ ] Perímetro de servicio configurado y probado
- [ ] Retención de bucket con bloqueo en evidencia y auditoría
- [ ] **Latencia de arranque en frío con red privada medida** en la región elegida, y el SLA fijado en consecuencia
- [ ] Dimensionado de subred verificado contra las instancias máximas previstas
- [ ] Sin subcolecciones bajo la sesión en Firestore
- [ ] Indexación desactivada en campos no consultados
- [ ] Instrumento de facturación activo en Identity Platform (si no, tope de 2 tenants)
- [ ] Autorización binaria activa
- [ ] Consumidores de eventos verificados como **idempotentes y reentrantes** (sin orden garantizado, sin replay)

## 13. Solución de problemas específicos de GCP

| Síntoma | Causa | Solución |
|---|---|---|
| Los pasos de extracción fallan con error de permisos | El modelo no está aceptado en el mercado | §4.6. **No hay recurso de Terraform**: es manual |
| Latencia p95 muy superior a la esperada en la ruta síncrona | Arranque en frío con red privada (**un minuto o más de establecimiento de conexión**) | `min_instances ≥ 1`; considere si necesita red privada en esa ruta |
| El servicio no escala por encima de ~100 instancias | Límite del egreso directo (**100–200 según región**) | Conector, o repartir en varios servicios |
| Un objeto "borrado" sigue accesible | **Borrado reversible activo por defecto** (7 días) | Desactivar la política. §4.2 |
| Documentos expirados aparecen en consultas | El TTL borra de forma diferida y **no transaccional** | Es esperado. La purga real es el proceso explícito de [12](12-retencion-y-borrado.md) §6 |
| Subcolecciones huérfanas tras expirar un caso | **El TTL no borra subcolecciones** | Colección plana. §4.2 |
| Error de límite de entradas de índice al escribir | **40.000 entradas de índice por documento** con mapas anidados | Desactivar la indexación de campos no consultados |
| Latencia alta en cada operación de cifrado | **La caché de material no está funcionando** | Es el problema de rendimiento conocido del Envelope AEAD sobre Cloud KMS. §6 |
| Consultas al índice determinista sin resultados tras un despliegue | Cambió la normalización o la longitud del HMAC | 🔴 **Compruébelo antes de reindexar**: puede haber corrompido el índice. Restaure la constante y verifique contra el ADR |
| Callback devuelve HTTP 429 | **Un solo slot por endpoint** | Es el motivo por el que no se usan callbacks para espera larga. §8.2 |
| Ejecución del workflow falla por tamaño | **512 KB acumulados por ejecución** | Solo punteros; liberar variables tras su último uso |
| Solo se pueden crear 2 tenants en Identity Platform | Sin instrumento de facturación | §4.3 |
| Un job largo se corta a mitad | Los jobs de más de 1 hora pueden sufrir cortes en mantenimiento | Diseñarlos reanudables con reintentos idempotentes |
| No hay traza de quién leyó un documento | Auditoría del plano de datos deshabilitada | §9. Habilítela; **no se puede recuperar el pasado** |

---

## 14. Identidad, variables, claves y prueba local

### 14.1 Identidad de los comercios

Cada comercio llama con el **token de identidad de su propia cuenta de servicio de Google**. API Gateway lo valida y la aplicación lo verifica de nuevo: RS256, emisor y audiencia exactos, `iat` obligatorio y una vida máxima de una hora, que es la que Google documenta para [estos tokens](https://docs.cloud.google.com/docs/authentication/token-types). El inquilino sale del mapa `sub`→inquilino, que el comercio no controla:

```bash
# El `sub` es el identificador único de la cuenta de servicio del comercio.
gcloud iam service-accounts describe "$OG_CLIENT_SA" --format='value(uniqueId)'
```

Ese valor se declara en `gcp_client_subjects` (`{ "<sub>" = "<tenant_id>" }`); Terraform escribe `platform_config/google:clients:<sub>:tenant_id`. El emisor, las claves y la audiencia son `gcp_oidc_issuer_uri`, `gcp_jwks_uri` y `gcp_oidc_audience`: para cuentas de servicio de Google, `https://accounts.google.com` y `https://www.googleapis.com/oauth2/v3/certs`. Los ejemplos de `terraform.tfvars` traen valores que hay que reemplazar. Identity Platform (§4.3) no interviene en esta identidad.

Con esos tres valores vacíos la aplicación **no arranca**. API Gateway usa su propia cuenta de servicio (`og-{env}-gateway`), que solo puede invocar el servicio de la API.

### 14.2 Variables que entrega Terraform

| Variable | Contenido |
|---|---|
| `OG_GCP_PROJECT`, `OG_CLOUD_PROVIDER=gcp` | Proyecto y proveedor |
| `OG_FIRESTORE_DATABASE` | Base de datos compartida (operación) |
| `OG_FIRESTORE_PLATFORM_DATABASE` | Base de plataforma, que la API y los jobs solo leen. Obligatoria y distinta de la anterior |
| `OG_ARTIFACT_BUCKET`, `OG_BIOMETRICS_BUCKET` | Depósitos de documentos y de biometría |
| `OG_SIGNER_SERVICE_ACCOUNT` | Cuenta que firma las URL de subida |
| `OG_OIDC_ISSUER`, `OG_OIDC_JWKS_URI`, `OG_OIDC_AUDIENCE` | Verificación de los tokens |
| `OG_KMS_KEY_ALIAS` | Llavero de Cloud KMS (no es un alias) |
| `OG_DEDICATED_KEY_TENANTS` | Inquilinos del plan dedicado; acorta la caché de su clave. Si un inquilino de plan dedicado falta en la lista, su cifrado falla |
| `OG_TENANT_IDS` | Inquilinos que recorren los trabajos por lotes |
| `OG_DOCUMENTAI_PROCESSOR_ID`, `OG_DOCUMENTAI_LOCATION` | Procesador de OCR. Sin procesador, el envío de un documento falla |
| `OG_VERTEX_MODEL_ID`, `OG_VERTEX_LOCATION` | Modelo y punto de acceso de Claude (§4.6). Los jobs no los necesitan |

### 14.3 Salud

La sonda es **`/healthz`**, en la raíz; responde solo `{"status": "ok"}`. `/v1/healthz` responde `401`, porque no es una ruta exenta. ⚠️ Cloud Run [reserva algunas rutas terminadas en «z»](https://docs.cloud.google.com/run/docs/known-issues): compruebe `/healthz` **desde fuera**, a través de la pasarela, en el primer despliegue.

### 14.4 Prueba local

`deploy/docker/docker-compose.yml` arranca la imagen con los adaptadores en memoria y **solo sirve `/healthz`**: sin emisor configurado, el resto responde `401`. Los recorridos se prueban con `pytest`, que usa un verificador de prueba o firma tokens con claves generadas en la prueba (`tests/unit/test_gcp_wiring.py`). En la prueba de cableado, el OCR, la MRZ y el modelo de lenguaje son los adaptadores de Google sobre dobles de sus clientes; la alineación y la detección de falsificación van en memoria.

### 14.5 Alta de inquilinos

Es la misma operación que en AWS ([ADR-0020](adr/0020-alta-de-inquilinos-como-operacion-del-paquete.md)); los argumentos, los bloqueos y los códigos de salida están en [16 — Despliegue en AWS](16-guia-de-despliegue-aws.md). Variables: `OG_CLOUD_PROVIDER=gcp`, `OG_GCP_PROJECT`, `OG_FIRESTORE_PLATFORM_DATABASE` (la única base que toca el alta; salida `gcp_firestore_platform_database_name`), `OG_FIRESTORE_DATABASE` (si la de operación no es la base por defecto; deben ser distintas) y, de forma opcional, `OG_DESTINATION_NAME`.

```bash
export OG_CLOUD_PROVIDER=gcp OG_GCP_PROJECT="<proyecto>"
export OG_FIRESTORE_DATABASE="og-<env>-shared" OG_FIRESTORE_PLATFORM_DATABASE="og-<env>-platform"
# Simula. --requester-client y --reviewer-client son el `sub` de cada cuenta de servicio.
python scripts/provision.py onboard --request alta.json --spec flujo.json \
  --requester-client "<sub>" --reviewer-client "<sub>"
# Aplica con la huella mostrada.
python scripts/provision.py onboard --request alta.json --spec flujo.json \
  --requester-client "<sub>" --reviewer-client "<sub>" \
  --apply --plan "<huella>" --actor "<quién aplica>"
python scripts/provision.py verify-chain
```

- El mapa `sub`→inquilino lo escribe Terraform (`gcp_client_subjects`); el alta solo lo lee. La clave de KMS de cada inquilino también la crea Terraform.
- **Quién opera el alta:** personas o un grupo de Google, declarados en `gcp_provisioning_operator_members`. Se recomienda un grupo (`group:alta-onboarding@example.com`), para que sumar o retirar a alguien no exija aplicar Terraform; también se admiten cuentas de personas (`user:operadora@example.com`). Cada quien ejecuta el script con sus propias credenciales, de modo que el registro de auditoría de Google (Data Access, §9) muestra a la persona que hizo cada alta; `--actor` sigue siendo declarativo. No se admiten cuentas de servicio, tampoco las de la API ni la purga. **Un grupo no debe contener la cuenta de la API ni la de la purga:** les daría escritura sobre la plataforma y Terraform no puede comprobarlo; revíselo al crear el grupo y al cambiar sus miembros. Reciben `roles/datastore.user` solo sobre la base de plataforma. La lista nace vacía: hasta completarla, solo quien administra el proyecto puede dar de alta.
- **Suspender:** `python scripts/provision.py suspend --tenant-id T --requester-client "<sub>" --reviewer-client "<sub>"` (con `--apply`, como el alta) cierra la API al inquilino; `onboard --reactivate` lo revierte. Es requisito de la baja ([ADR-0024](adr/0024-destruccion-automatica-de-la-clave-del-comercio.md)).
- Después de publicar una especificación hay que **renovar la API** (una revisión nueva de Cloud Run): el registro de flujos se carga una vez por proceso.

## 15. Pendiente

Con lo que hay hoy, un despliegue en Google **no atiende altas reales**.

- **Procesador y modelo:** hay que crear el procesador Enterprise Document OCR y declararlo en `gcp_documentai_processor_id` (Terraform no lo crea), y elegir y habilitar el modelo (§4.6).
- **Geometría del OCR:** si Document AI endereza la imagen (`transforms`), las cajas no corresponden a la original y se descartan. Falta medir con fotos reales con qué frecuencia ocurre.
- **Quién opera el alta:** `gcp_provisioning_operator_members` nace vacía; hay que declarar el grupo o las personas (§14.5).
- **Base de plataforma, sin verificar en un proyecto real:** que la escritura con la identidad de la API y de la purga se rechace, y que la condición de IAM por base funcione con `roles/datastore.viewer`. **Riesgo residual:** la API sigue escribiendo sesiones, auditoría y claves de todos los inquilinos.
- **Cuota gratuita (documentación consultada el 23/12/2026; no verificado en un proyecto real):** aplica a una sola base de Firestore por proyecto, la primera que se crea sin ella; la otra se cobra por uso. Las lecturas de plataforma quedan fuera de la cuota gratuita si esta recae en la base de operación ([cuotas](https://cloud.google.com/firestore/quotas)).
- **Posible bloqueo previo al primer despliegue (misma página, no verificado en un proyecto real):** la cuota de bases con CMEK por proyecto es **0 por defecto** y se pide por formulario. Ya afectaba a la primera base; con dos bases (más las de inquilinos premium) hay que pedir las suficientes.
- **Permiso de Vertex AI, sin verificar en un proyecto real que el permiso único baste:** la cuenta de la API invoca el modelo con un rol propio que solo tiene `aiplatform.endpoints.predict` (§4.3); no recibe ningún rol predefinido de Vertex AI. El estado de Terraform va además en otro proyecto (§4.0).
- **Límite conocido del registro de cambios** (anotado el 23/12/2026; mismo responsable): un `chain_break` falsificado sin hueco de numeración sigue mostrando una alteración solo como «reconocida».
- **Prueba de vida y comparación de rostro:** la comparación (`InsightFaceMatch`) tampoco está configurada en Google. Por decisión del titular, Google queda «solo documento» hasta contratar un proveedor; un flujo con selfie no puede completarse. Un flujo solo documento puede terminar `APPROVED`, también con emisor `MIDDLEWARE`, sin comparar ningún rostro si el flujo publicado así lo define: es la consecuencia aceptada de «Google solo documento» y es política del núcleo, igual que en AWS. Antes de activar el cotejo facial en Google hay que definir la medición de calidad del rostro (`InsightFaceMatch.assess_quality`, en `src/onboarding_generico/adapters/providers/cv_providers.py`), que hoy lanza `NotImplementedError`.
- **Barridos programados:** apagados por defecto. Cada entorno los enciende con `gcp_enable_retention_sweep` y `gcp_enable_expiry_sweep`, solo cuando todos los inquilinos de `tenants` tengan su alta aplicada en ese entorno (el alta escribe la concesión de `svc-gdpr`; un inquilino sin alta hace fallar el barrido). La alerta de fallos cubre los jobs de purga y `expire`.
- **Solicitudes de supresión:** `/internal/erasure-requested` no existe, así que `enable_eventarc_trigger` debe seguir apagado; el barrido de retención no lee solicitudes. Una supresión se atiende ejecutando el job de la API con `purge --tenant-id T [--session-id S]`. La baja completa de un inquilino suspendido se pide con `purge --tenant-id T --shred-tenant-key` (no admite `--session-id`); mientras el barrido de retención siga apagado, se completa repitiendo el pedido pasadas 2 horas y vencido el último plazo ([12 §5.3](12-retencion-y-borrado.md)). **Es irreversible.**
- **Retención legal:** el job de purga termina con código distinto de cero solo si quedó algo en `failed`; un expediente conservado por ley (`retained`) no es un error. Un simulacro (`purge --dry-run`) registra las cantidades y los identificadores de sesión que no pudo evaluar y termina con código 0; solo termina con error si no produjo informe. En `prd` los documentos no vencen por edad: el plazo lo aplica solo la purga, así que no corre mientras el barrido de retención siga apagado.
- **Publicación de imágenes:** ningún flujo publica en Artifact Registry (`imagenes.yml` publica en GHCR); hay que construir y subir la imagen de la API a mano. Los jobs usan la misma imagen que el servicio.
- **Orquestador:** apagado. Si se enciende, la cuenta de ejecución necesitará `roles/run.invoker` sobre los servicios que llame (`invoker_members`), también sobre la API, que ya no lo recibe por ser la de la pasarela.
- **Comandos de esta guía que no existen todavía:** no hay verificación de aislamiento contra un proyecto desplegado (§5.2 y §11), ni existe `deploy/gcp/Dockerfile.worker` (§10).
- **Solo se confirma con un proyecto real:** que Document AI y Claude respondan (modelo habilitado, región y cuota), que la pasarela acepte los tokens y las rutas con `:`, la salud desde fuera, la firma de URL por IAM, los permisos efectivos de cada identidad, los índices y la contención de Firestore, y la destrucción programada en KMS.

---

## Referencias

- [`docs/referencias/gcp-paridad-de-servicios.md`](referencias/gcp-paridad-de-servicios.md) — fuente de todos los límites y comportamientos citados: API Gateway e Identity Platform (tope de 2 tenants sin facturación, límites de tasa); Cloud Workflows (512 KB acumulados, 10 ramas, 400 caracteres, callbacks de 12 h con un slot); Cloud Run (32 GiB / 8 vCPU / 60 min, relación CPU↔memoria, tmpfs, concurrencia, GPU y su inconsistencia documental, arranque en frío); Firestore (TTL sin subcolecciones, 40.000 índices por documento, 100 bases de datos); almacenamiento (**borrado reversible por defecto**, bloqueo de bucket); Cloud KMS (30 días por defecto, mínimo no verificado, aprovisionamiento automático sin Firestore); ausencia de aislamiento en plano de datos y controles compensatorios; Document AI (cobertura estadounidense, regionalización, límites de páginas, deprecaciones); modelo de IA (aceptación manual, endpoints, payload de 30 MB); auditoría (**deshabilitada por defecto**, 400 días de retención); Secret Manager (64 KiB, 600 lecturas/min, sin rotación gestionada); Artifact Registry y autorización binaria; red (egreso directo con 100–200 instancias, retrasos de conexión, dimensionado de subred, perímetro de servicio).
- [05 — Multitenancy](05-multitenancy-y-aislamiento.md) · [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) · [07 — Orquestación](07-orquestacion.md) · [10 — Multinube](10-multicloud-aws-gcp.md) · [12 — Retención y borrado](12-retencion-y-borrado.md) · [16 — Despliegue AWS](16-guia-de-despliegue-aws.md)
