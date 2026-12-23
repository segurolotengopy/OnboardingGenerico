# Utilidades

| Script | Qué hace | Cuándo se usa |
|---|---|---|
| `check_docs_links.py` | Verifica que ningún enlace relativo de la documentación esté roto | Integración continua, y antes de una entrega documental |
| `validate_flow_spec.py` | Valida una especificación de flujo contra su esquema JSON y contra el Registro de Capacidades | Antes de publicar una versión nueva de un flujo |
| `provision.py` | Alta de un inquilino (`onboard`), publicación de especificaciones globales (`publish-global`) y verificación del registro de cambios (`verify-chain`). Simula por defecto ([ADR-0020](../docs/adr/0020-alta-de-inquilinos-como-operacion-del-paquete.md)) | Al incorporar un cliente B2B o publicar un flujo para todos |
| `bootstrap_tenant.py` | **Obsoleto**: use `provision.py`. Se conserva hasta que el titular autorice eliminarlo | No usar |
| `build_lambda_zip.py` | Arma los zips de las funciones Lambda con firma de código (`base` y `vision`) | Antes de firmar y publicar una versión |
| `verify_mrz.py` | Valida una MRZ y muestra el detalle de cada dígito de control | Diagnóstico de rechazos documentales |

Funcionan con la biblioteca estándar de Python y no requieren credenciales de nube, con dos salvedades: `provision.py` contra AWS necesita el extra `aws` y las credenciales del rol operador, y `build_lambda_zip.py` descarga las dependencias con `pip`.

## Empaquetado de las funciones Lambda

**Funciones zip** (firmadas, ADR-0018). La versión de Python y la arquitectura salen del módulo de Terraform `aws/compute`:

```bash
python scripts/build_lambda_zip.py --output dist/lambda/onboarding-aws.zip
python scripts/build_lambda_zip.py --variant vision --output dist/lambda/onboarding-aws-vision.zip
```

| Variante | Contenido | Funciones |
|---|---|---|
| `base` (por defecto) | Paquete y extra `aws` | Todas las que no miden la calidad de la foto |
| `vision` | Lo anterior más el extra `aws-vision` (OpenCV sin interfaz gráfica y numpy) | `api` (manejador `api_sessions`) |

El `handler` de cada función es `onboarding_generico.handlers.aws.lambda_handlers.<nombre>`. Los dos zips se firman con el mismo perfil antes de publicarlos (guía de despliegue en AWS, sección 4.5.1). El script falla si el paquete descomprimido supera los 250 MB que admite Lambda, capas incluidas.

Las dependencias salen solo de `deploy/lambda/requirements-aws-arm64.txt` y `deploy/lambda/requirements-aws-vision-arm64.txt`, con versiones fijas y hashes (`--require-hashes`). Los comandos para regenerarlos están en la ayuda del script. `--deps-dir` es solo para pruebas: no comprueba hashes.

**Funciones de imagen** (`deploy/docker/Dockerfile.lambda`). `HANDLER` es el nombre de la función en `lambda_handlers`:

```bash
docker build --platform linux/amd64 -f deploy/docker/Dockerfile.lambda \
    --build-arg HANDLER=api_sessions -t onboarding-generico/lambda:local .
```

Por defecto la imagen instala solo el extra `aws`. Con `--build-arg WITH_VISION=true` suma `aws-vision` (OpenCV y numpy), que necesita `api_sessions`.

### Qué sirve cada artefacto

| Manejador | Zip firmado | Imagen |
|---|---|---|
| `lambda_authorizer`, `pre_token_generation`, `gdpr_purge`, `expire_sessions`, `composer` | sí, `base` | sí, con `HANDLER` |
| `api_sessions` | sí, `vision` | sí, con `HANDLER` y `WITH_VISION=true` |
| `step_dispatch` | incluido, pero todavía no está implementado | igual |
| Inferencia (`preprocess`, `ocr`, `field-extraction`, `face-match`) | no | no: no tienen manejador en `lambda_handlers` y ningún artefacto incluye el extra `cv` completo |
