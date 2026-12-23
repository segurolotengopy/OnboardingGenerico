# Registro de cambios

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).
Este proyecto sigue [Versionado Semántico](https://semver.org/lang/es/).

## [No publicado]

### Añadido

- **Sesión y auditoría en un solo guardado** (`save_with_audit` en el puerto de repositorio, `PendingAudit.commit`): el guardado final de documento, selfie y decisión escribe la sesión y sus eventos de auditoría todo o nada. Si la auditoría no se puede escribir, la sesión no queda guardada; antes quedaba la evidencia sin sus eventos. En DynamoDB es una transacción; en Firestore, una transacción con lecturas antes de escrituras. Ante una secuencia de auditoría tomada por otro escritor se reencadena y se reintenta hasta tres veces. En DynamoDB un conflicto entre transacciones se informa como conflicto de versión, y los eventos de otra sesión o de otro inquilino se rechazan antes de llamar a AWS.
- **Marca de purga** (`domain/session.py`, `application/purge_tenant_data.py`): después de purgar un alta sobrevive un registro mínimo —identificador, inquilino, estado `PURGED` y fechas— sin sujeto, referencia externa, pasos, artefactos ni evidencias, como pide el documento de retención. Purgar dos veces no tiene efecto (`skipped_purged`). Se elimina `delete_session_data` del puerto y de los tres adaptadores. `PURGE_COMPLETED.objects_deleted` cuenta los objetos de esa sesión, no el acumulado. Si una sesión cambia mientras se purga, el barrido sigue con las demás, la informa en `failed` y no destruye la clave del inquilino hasta que no quede ninguna pendiente.
- **Persistencia real de sesiones en AWS y Google.** Hasta ahora ninguno de los dos adaptadores podía leer una sesión, y el de Firestore tampoco la escribía. Un códec común (`adapters/session_codec.py`) guarda el agregado entero —sujeto, pasos, artefactos, evidencias y atributos, incluida la atadura de la prueba de vida— con versión de esquema.
  - **DynamoDB** (`adapters/aws/persistence.py`): la sesión es un solo ítem `SESSION#<id>`; lectura consistente, listado por estado y por referencia externa, traza de auditoría paginada y borrado del expediente. Ya no se escribe texto en el atributo de TTL.
  - **Firestore** (`adapters/gcp/persistence.py`): un documento por sesión escrito dentro de una transacción, con control de versión.
  - **Auditoría sin secuencias duplicadas:** la clave del evento depende solo de la sesión y de su número de secuencia, y la escritura es condicional. Dos escritores con la misma secuencia ya no escriben los dos: el segundo recibe `AuditSequenceConflictError`.
- **Borrado por carpeta en S3 y en Cloud Storage** (`delete_prefix`): elimina todas las versiones (y marcadores de borrado) de cada objeto, nunca sale de la carpeta del inquilino y falla si algo no se pudo borrar.
- **Depósitos separados en AWS:** los documentos van al depósito de artefactos y la selfie, el video y la foto de referencia de la prueba de vida al de biometría (`OG_BIOMETRICS_BUCKET`; si no está definida se usa el de artefactos).
- **Firma de código en Lambda** ([ADR-0018](docs/adr/0018-firma-de-codigo-en-lambda.md), issue #14): Terraform crea un perfil de firma de AWS Signer y una configuración de firma con política `Enforce` en los tres entornos; las funciones empaquetadas en zip la exigen, de modo que AWS rechaza un paquete que no firmó ese perfil. Las funciones con imagen de contenedor quedan con excepción escrita (`CKV_AWS_272`), porque Lambda no admite firma de código en imágenes. La guía de despliegue describe el procedimiento manual de firma; todavía no existe un flujo automático de publicación a AWS.
- **Rekognition provisional en AWS** ([ADR-0017](docs/adr/0017-rekognition-face-liveness-como-excepcion-temporal-al-adr-0009.md), excepción temporal al ADR-0009, revisión a más tardar el 16/06/2027): la foto de referencia que AWS verificó se guarda como artefacto biométrico `LIVENESS_REFERENCE` en la carpeta del inquilino y de la sesión, cifrada con la clave de la plataforma y con la misma fecha de purga que la selfie. La prueba de vida solo pasa con estado `SUCCEEDED`, confianza de 0,90 o más, reto de movimiento con luces y foto de referencia. Los clientes de la CNBV quedan fuera (regla escrita, sin control técnico). Nueva variable `OG_STORAGE_KMS_KEY_ARN`; Terraform concede a las funciones solo `rekognition:CreateFaceLivenessSession` y `rekognition:GetFaceLivenessSessionResults`.
- `LivenessResult` informa `injection_reported`, `provider_status` y `challenge`; la evidencia de liveness lleva el puntaje `injection_reported`. El nivel PAD de Rekognition se registra como `aws-declared:iBeta-PAD-L2@2023-10-19`.
- **Repetir la prueba de vida** (`LivenessResult.retry_allowed`, `liveness.retry_allowed` en la respuesta de la selfie): la persona puede crear otra si la anterior no llegó a evaluarse (creada, en curso o vencida) o si AWS la dio por superada sin entregar la foto. Tras un puntaje bajo, un reto distinto, un `FAILED` o una inyección detectada, no.
- La auditoría registra la creación, el uso y la anulación de cada prueba de vida con un hash, nunca con su identificador.
- `api/openapi.yaml` documenta `POST /sessions/{sessionId}/selfie` y enumera las rutas del contrato que todavía no coinciden con el código.

### Corregido

- **Documento sin MRZ legible** (`application/submit_document.py`, `domain/session.py`): al exigir los pasos alcanzables para decidir, un documento sin zona de lectura mecánica dejaba abierta la validación cruzada y la sesión no se podía decidir nunca. Ahora ese paso se cierra como `SKIPPED`, igual que la lectura de la MRZ, y un paso abierto de una capacidad que ningún caso de uso ejecuta deja de contar como alcanzable. La decisión resultante es la misma que antes del cambio. Una prueba recorre todos los desenlaces del documento y exige que la decisión nunca quede bloqueada después de documento y selfie.
- **Terraform de AWS alineado con el código** (`infra/terraform`):
  - Las políticas por inquilino usan el prefijo `tenants/<inquilino>/`, que es donde el código escribe; antes apuntaban a `<inquilino>/` y no habrían autorizado ningún objeto.
  - Las funciones reciben las variables que el código lee: `OG_ENVIRONMENT`, `OG_CLOUD_PROVIDER=aws` (sin ella arrancaban con los adaptadores en memoria), `OG_REGION`, `OG_LOG_LEVEL`, `OG_SERVICE_NAME`, `OG_ARTIFACT_BUCKET` (documentos) y `OG_BIOMETRICS_BUCKET`. Se retiraron las que nadie leía.
  - El rol de ejecución puede leer, escribir y borrar (incluidas las versiones) en `tenants/*` de los depósitos de documentos y de biometría, listar solo ese prefijo, y operar sobre la tabla `core` y sus índices. Se niega toda subida que no use la clave KMS de la plataforma.
  - Nueva prueba `tests/unit/test_terraform_wiring.py`, que falla si Terraform pasa una variable que el código no lee o si una política pierde el prefijo `tenants/`.
  - **Pendiente, todavía sin coincidir entre Terraform y el código:** el depósito de especificaciones (el código espera `og-{env}-specs` y Terraform no lo crea); la máquina de estados (el código arma un ARN con el sufijo `-onboarding` y Terraform la llama `-onboarding-saga`); el alias de KMS (el código usa por defecto `alias/og-dev-tenant`, que no existe; Terraform crea `alias/og-{env}-platform` y uno por inquilino); y el contexto de cifrado (las políticas exigen la clave `tenant` y el código envía `tenant_id`).
- **Enlaces de descarga de otro inquilino** (`presign_get` en S3 y en Cloud Storage): se generaba el enlace sin comprobar que la clave fuera del inquilino que lo pedía. Ahora falla con `TenantIsolationError` antes de llamar al proveedor, igual que la lectura; también se rechazan las claves con `..`.
- **Selfie antes del documento** (`application/submit_selfie.py`): respondía como si todo hubiera salido bien, con pasos `SUCCEEDED` y evidencias que no se guardaban, escribía eventos `STEP_COMPLETED` falsos y pagaba la comparación facial. Ahora responde 409 antes de consumir la prueba de vida, que sigue utilizable.
- **Decisión con pasos abiertos** (`application/resolve_decision.py`): pedir la decisión mientras queda algún paso requerido que la persona **todavía puede completar** responde 409 con la lista de pasos (`details.open_steps`), en vez de abrir un caso de revisión humana. Si los pasos abiertos ya no se pueden completar (una dependencia terminó `INCONCLUSIVE` o `FAILED`, o la prueba de vida quedó usada y sin liberar), la decisión sigue y la sesión va a revisión humana, como antes. Tras un rechazo de la prueba de vida, la comparación facial queda `SKIPPED` y la sesión se puede decidir. **Pendiente:** las altas abandonadas necesitan un vencimiento propio.
- **Anulación tras un fallo técnico:** al liberar una prueba de vida por un fallo técnico se escribe `LIVENESS_ATTEMPT_VOID` con `reason: technical_failure`; la anulación por intento no evaluado lleva `reason: not_evaluated`. Si el guardado final tuvo éxito y solo falló la escritura de la auditoría, no se libera ni se anula nada.
- **Identidad en los manejadores de AWS** (`handlers/aws/lambda_handlers.py`): el inquilino y el principal salen solo del autorizador; si faltan, la respuesta es 401. Antes se aceptaban desde el cuerpo del pedido. El identificador de sesión se toma de la ruta, no del cuerpo. En `/reviews:next` y `/reviews:resolve` el revisor es el principal autenticado: ya no se acepta un `reviewer` en el cuerpo, con lo que nadie puede declararse el revisor asignado ni escribir texto libre como actor de la auditoría.
- **GCP** (`handlers/gcp/entrypoints.py`): un campo obligatorio ausente responde 400 con el mismo sobre de error que AWS; antes daba 500. Un `KeyError` interno de un caso de uso sigue siendo 500.
- **Contrato** (`api/openapi.yaml`): describe solo las rutas que tienen manejador (`/sessions`, `/artifacts`, `/liveness`, `/selfie`, `/decision`, `/reviews:next`, `/reviews:resolve`, `/healthz`), en snake_case y con las respuestas reales; las rutas sin implementar se retiraron y quedan enumeradas en la descripción. `/decision` es `POST`.
- **Clave de caché de material criptográfico** (`crypto/material_cache.py`): escapa inquilino y propósito, de modo que dos pares distintos no comparten entrada y la invalidación de un inquilino no alcanza a otro. Solo afecta a la caché en memoria; ningún dato cifrado cambia.
- **AAD inyectivo** (`crypto/envelope.py`): `build_aad` escapa `%`, `|` y `=` en claves y valores del contexto, de modo que contextos distintos ya no producen el mismo AAD. Los contextos sin esos caracteres generan los mismos bytes de antes; `ENVELOPE_VERSION` no cambia.
- **Prueba de vida atada a su onboarding** (`application/submit_selfie.py`): la selfie se aprobaba con un `liveness_session_id` ausente, inventado o ya usado en otro onboarding. Ahora el identificador pertenece a una sola sesión y se usa una sola vez, con bloqueo optimista.
- **Rekognition** (`adapters/aws/ai.py`): `ClientRequestToken` es único por llamada (antes lo compartían todas las sesiones de un inquilino) y la vigencia informada no supera los 180 segundos.
- **Rutas de GCP** (`handlers/gcp/entrypoints.py`): las rutas que reciben `request` respondían siempre 422.
- **Comparación facial sin foto verificada** (`application/submit_selfie.py`): sin foto de referencia, la selfie se comparaba consigo misma y daba coincidencia. Ahora no se compara, el paso queda en negativo y la decisión no aprueba. La decisión también rechaza una prueba de vida con veredicto `FAIL` aunque su puntaje sea alto.
- **GCP sin aprobación por selfie hasta integrar el SaaS:** `SaasLivenessClient` todavía no entrega foto de referencia, así que todo flujo con comparación facial termina en `FACE_NO_MATCH`. Antes aprobaba comparando la selfie consigo misma.
- **Cifrado en S3** (`adapters/aws/persistence.py`): `SSEKMSKeyId` usa el ARN de la clave (la política del bucket compara el ARN, no un alias); sin ARN configurado falla con `ConfigurationError`.
- La ranura `LIVENESS_REFERENCE` no se puede subir como documento ni declarar en una especificación de flujo.
- **Foto de referencia protegida:** cerrado el paso de prueba de vida, crear otra responde 409 y la selfie ya no se puede volver a enviar. Antes se podía reemplazar la foto válida.
- **Un rechazo no se esquiva con llamadas simultáneas:** una prueba de vida usada impide crear otra hasta que se libere, y solo se libera si no llegó a evaluarse, si hubo un fallo técnico antes de un rechazo o si se superó pero el paso aún no podía cerrar. Antes, crear otra o enviar un documento durante la evaluación impedía guardar el rechazo y permitía repetir. Si el servidor se corta a mitad de la evaluación, la sesión va a revisión humana.
- **Decisión** (`application/resolve_decision.py`): se guarda con la versión leída, así que un cambio simultáneo da conflicto en vez de perderse. Una sesión con prueba de vida o comparación facial sin esa evidencia va a revisión, nunca se aprueba sola. **El orden importa:** en un flujo donde esos pasos dependen del documento, una selfie enviada antes se rechaza con 409 y no consume la prueba de vida.
- **Umbral de prueba de vida:** el global es el piso, el inquilino solo puede exigir más y el motivo informa el umbral aplicado.
- **Auditoría después de guardar:** si falla el guardado de la sesión, ya no quedan eventos de pasos o decisiones que no se guardaron. Los eventos se encadenan al escribirlos, con la cadena leída en ese momento.
- **Ranuras de documento** (`application/submit_document.py`): solo se aceptan `DOC_FRONT` y `DOC_BACK`. Antes una selfie se guardaba como documento y sin fecha de purga.
- **Índice de búsqueda cifrado** (`crypto/envelope.py`): el nombre del campo se escapa en el beacon, porque dos pares distintos de campo y valor podían dar el mismo índice. `derive_key` y el AAD de Cloud KMS usan el mismo escape. No cambia ningún byte para los valores en uso.

### Cambiado

- **Validación V4:** se rechaza un flujo cuya comparación facial no dependa de una prueba de vida.
- `LivenessSessionTicket` figura en el contrato en `snake_case`, como ya respondía la API.
- **`LivenessPort.get_result`** exige `session_id` (palabra clave).
- **Integradores:** hay que crear la prueba de vida con `POST /v1/sessions/{id}/liveness` antes de enviar la selfie.

## [0.1.0] — 2026-08-21

Primera generación del repositorio: arquitectura, infraestructura y núcleo funcional.

### Añadido

- **Documentación** (`docs/`): 21 documentos de arquitectura, cumplimiento y operación, y 15 registros de decisión de arquitectura (ADR-0001 a ADR-0015).
- **Investigación de respaldo** (`docs/referencias/`): síntesis verificada de las arquitecturas de referencia de AWS, la matriz de paridad AWS→GCP con sus nueve brechas, y el marco normativo aplicable a Bolivia, Paraguay, México y la Unión Europea a agosto de 2026.
- **Núcleo del dominio** (`src/onboarding_generico/domain/`): implementación completa y probada de ICAO Doc 9303 (dígito de control 7-3-1, formatos TD1, TD2 y TD3, dígito compuesto), máquina de estados de la sesión, motor de decisión por umbrales del inquilino, y cadena de auditoría encadenada por hash.
- **Motor de composición** (`src/onboarding_generico/composer/`): parseo, validación y compilación de especificaciones de flujo a un plan de ejecución agnóstico, con emisores a Amazon States Language y a YAML de Cloud Workflows.
- **Capa criptográfica** (`src/onboarding_generico/crypto/`): cifrado de sobre por inquilino con `tenant_id` como Associated Data, política de cifrado por atributo y caché de material con carga atómica.
- **Puertos y adaptadores**: 17 puertos del núcleo; adaptadores en memoria completos y funcionales; esqueletos con firma y mapeo definidos para AWS, GCP y proveedores de visión artificial.
- **Infraestructura como código** (`infra/terraform/`): 20 módulos (10 para AWS, 10 para GCP) y tres entornos, con aislamiento ABAC real, cifrado por inquilino, orquestación híbrida y flujo de purga.
- **Contratos** (`api/`): especificación OpenAPI 3.1 y esquemas JSON del registro de capacidades, del conjunto canónico de datos de identidad y del resultado de verificación.
- **Integración continua** (`.github/workflows/`): calidad de código, pruebas, análisis de seguridad, validación de infraestructura y construcción de imágenes.
- **Pruebas**: 362 pruebas unitarias, de contrato y de arquitectura, más una prueba de humo sin dependencias externas.

### Corregido respecto de la especificación de origen

Ocho afirmaciones de la especificación previa se verificaron contra documentación oficial y resultaron falsas, obsoletas o mal atribuidas. Se documentan con evidencia en [`docs/20-fe-de-erratas-del-spec-original.md`](docs/20-fe-de-erratas-del-spec-original.md). Las de mayor impacto:

- El límite de memoria de AWS Lambda es de 128 MB a 10 240 MB, no 3 008 MB, y no existe ningún requisito de memoria vinculado a AVX-512.
- El ahorro del 72,5 % con Express Workflows no está respaldado por ninguna fuente; el costo debe calcularse por flujo.
- La reducción del 77 % del costo de KMS **no** se obtuvo con `CachingCryptoMaterialsManager`: la fuente lo describe como la causa del problema de *cache stampede*.
