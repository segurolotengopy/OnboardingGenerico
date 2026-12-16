# Registro de cambios

Formato basado en [Keep a Changelog](https://keepachangelog.com/es-ES/1.1.0/).
Este proyecto sigue [Versionado Semántico](https://semver.org/lang/es/).

## [No publicado]

### Añadido

- **Rekognition provisional en AWS** ([ADR-0017](docs/adr/0017-rekognition-face-liveness-como-excepcion-temporal-al-adr-0009.md), excepción temporal al ADR-0009, revisión a más tardar el 16/06/2027): la foto de referencia que AWS verificó se guarda como artefacto biométrico `LIVENESS_REFERENCE` en la carpeta del inquilino y de la sesión, cifrada con la clave de la plataforma y con la misma fecha de purga que la selfie. La prueba de vida solo pasa con estado `SUCCEEDED`, confianza de 0,90 o más, reto de movimiento con luces y foto de referencia. Los clientes de la CNBV quedan fuera (regla escrita, sin control técnico). Nueva variable `OG_STORAGE_KMS_KEY_ARN`; Terraform concede a las funciones solo `rekognition:CreateFaceLivenessSession` y `rekognition:GetFaceLivenessSessionResults`.
- `LivenessResult` informa `injection_reported`, `provider_status` y `challenge`; la evidencia de liveness lleva el puntaje `injection_reported`. El nivel PAD de Rekognition se registra como `aws-declared:iBeta-PAD-L2@2023-10-19`.

### Corregido

- **AAD inyectivo** (`crypto/envelope.py`): `build_aad` escapa `%`, `|` y `=` en claves y valores del contexto, de modo que contextos distintos ya no producen el mismo AAD. Los contextos sin esos caracteres generan los mismos bytes de antes; `ENVELOPE_VERSION` no cambia.
- **Prueba de vida atada a su onboarding** (`application/submit_selfie.py`): la selfie se aprobaba con un `liveness_session_id` ausente, inventado o ya usado en otro onboarding. Ahora el identificador pertenece a una sola sesión y se usa una sola vez, con bloqueo optimista.
- **Rekognition** (`adapters/aws/ai.py`): `ClientRequestToken` es único por llamada (antes lo compartían todas las sesiones de un inquilino) y la vigencia informada no supera los 180 segundos.
- **Rutas de GCP** (`handlers/gcp/entrypoints.py`): las rutas que reciben `request` respondían siempre 422.
- **Comparación facial sin foto verificada** (`application/submit_selfie.py`): sin foto de referencia, la selfie se comparaba consigo misma y daba coincidencia. Ahora no se compara, el paso queda en negativo y la decisión no aprueba. La decisión también rechaza una prueba de vida con veredicto `FAIL` aunque su puntaje sea alto.
- **GCP sin aprobación por selfie hasta integrar el SaaS:** `SaasLivenessClient` todavía no entrega foto de referencia, así que todo flujo con comparación facial termina en `FACE_NO_MATCH`. Antes aprobaba comparando la selfie consigo misma.
- **Cifrado en S3** (`adapters/aws/persistence.py`): `SSEKMSKeyId` usa el ARN de la clave (la política del bucket compara el ARN, no un alias); sin ARN configurado falla con `ConfigurationError`.
- La ranura `LIVENESS_REFERENCE` no se puede subir como documento ni declarar en una especificación de flujo.

### Cambiado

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
