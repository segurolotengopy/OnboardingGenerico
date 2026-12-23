# Utilidades

| Script | Qué hace | Cuándo se usa |
|---|---|---|
| `check_docs_links.py` | Verifica que ningún enlace relativo de la documentación esté roto | Integración continua, y antes de una entrega documental |
| `validate_flow_spec.py` | Valida una especificación de flujo contra su esquema JSON y contra el Registro de Capacidades | Antes de publicar una versión nueva de un flujo |
| `bootstrap_tenant.py` | Genera el plan de alta de un inquilino nuevo | Al incorporar un cliente B2B |
| `build_lambda_zip.py` | Arma el zip de las funciones Lambda con firma de código | Antes de firmar y publicar una versión |
| `verify_mrz.py` | Valida una MRZ y muestra el detalle de cada dígito de control | Diagnóstico de rechazos documentales |

Ninguno requiere credenciales de nube. `build_lambda_zip.py` descarga las dependencias con `pip`; los demás funcionan con la biblioteca estándar de Python.

## Empaquetado de las funciones Lambda

**Funciones zip** (firmadas, ADR-0018). La versión de Python y la arquitectura salen del módulo de Terraform `aws/compute`:

```bash
python scripts/build_lambda_zip.py --output dist/lambda/onboarding-aws.zip
```

El mismo zip sirve a todas; el `handler` de cada función es `onboarding_generico.handlers.aws.lambda_handlers.<nombre>`. El zip se firma antes de publicarlo (guía de despliegue en AWS, sección 4.5.1).

Las dependencias salen solo de `deploy/lambda/requirements-aws-arm64.txt`, con versiones fijas y hashes (`--require-hashes`). El comando para regenerarlo está en la ayuda del script. `--deps-dir` es solo para pruebas: no comprueba hashes.

**Funciones de imagen** (`deploy/docker/Dockerfile.lambda`). `HANDLER` es el nombre de la función en `lambda_handlers`:

```bash
docker build --platform linux/amd64 -f deploy/docker/Dockerfile.lambda \
    --build-arg HANDLER=api_sessions -t onboarding-generico/lambda:local .
```

La imagen instala solo el extra `aws`: no incluye las bibliotecas de visión artificial.

### Qué sirve cada artefacto

| Manejador | Zip firmado | Imagen |
|---|---|---|
| `lambda_authorizer`, `pre_token_generation`, `api_sessions`, `gdpr_purge`, `expire_sessions`, `composer` | sí | sí, con `HANDLER` |
| `step_dispatch` | incluido, pero todavía no está implementado | igual |
| Inferencia (`preprocess`, `ocr`, `field-extraction`, `face-match`) | no | no: no tienen manejador en `lambda_handlers` y ningún artefacto incluye el extra `cv` |
