# Utilidades

| Script | Qué hace | Cuándo se usa |
|---|---|---|
| `check_docs_links.py` | Verifica que ningún enlace relativo de la documentación esté roto | Integración continua, y antes de una entrega documental |
| `validate_flow_spec.py` | Valida una especificación de flujo contra su esquema JSON y contra el Registro de Capacidades | Antes de publicar una versión nueva de un flujo |
| `bootstrap_tenant.py` | Genera el plan de alta de un inquilino nuevo | Al incorporar un cliente B2B |
| `seed_tenant.py` | Escribe en AWS los datos de un inquilino que la aplicación lee (por defecto solo simula) | Después de aplicar Terraform, al incorporar un cliente |
| `build_lambda_zip.py` | Arma el zip de las funciones Lambda con firma de código | Antes de firmar y publicar una versión |
| `verify_mrz.py` | Valida una MRZ y muestra el detalle de cada dígito de control | Diagnóstico de rechazos documentales |

`seed_tenant.py` es el único que usa credenciales de nube (incluso al simular, porque lee lo que ya existe) y necesita el extra `aws` (`pip install -e ".[aws]"`). `build_lambda_zip.py` descarga las dependencias con `pip`, sin credenciales. Los demás funcionan con la biblioteca estándar de Python.

## Alta de un inquilino (`seed_tenant.py`)

```bash
python scripts/seed_tenant.py --env dev --region REGION --specs-bucket DEPOSITO \
    --tenant-id acme --jurisdiction MX --tier standard \
    --client-id ID_DEL_CLIENTE --reviewer-client-id ID_DEL_REVISOR \
    --spec flujo.json            # agregar --apply para escribir
```

- Escribe el catálogo de capacidades y los vínculos del inquilino (según los pasos de la especificación), los permisos de los clientes y de `svc-gdpr` (`tenant:purge`), la especificación validada y la configuración, en ese orden. Si se corta, repetirlo completa lo que falta.
- Sin `--apply` no escribe. Repetirlo con los mismos datos no cambia nada. Muestra las acciones que se agregan (`+`) y se quitan (`-`) en cada concesión.
- **La especificación se publica en el alcance del inquilino**, aunque el archivo diga `GLOBAL`.
- Si algo ya existe y es distinto (`difiere`), no escribe ningún ítem; `--overwrite` lo reemplaza. Lo marcado como `bloqueado` (una versión ya publicada, un proveedor inactivo o una resolución que quedaría ambigua o sin proveedor) no se reemplaza con `--overwrite`, y el script termina con código 1.
- El catálogo es de toda la plataforma y solo crece: a un proveedor existente se le agregan países o documentos (`ampliar`) sin borrar ni cambiar filas.
- No crea claves ni llama a KMS.
- El vínculo de cada cliente de Cognito con su inquilino lo escribe Terraform, que crea los clientes; este script no lo escribe.

| Opción | Para qué |
|---|---|
| `--global-spec` | Publica la especificación en `GLOBAL`. **Afecta a todos los inquilinos.** Antes comprueba a cada uno de `OG_TENANT_IDS` y de `--existing-tenant`, además de los que tienen especificación propia; sin esa lista no publica |
| `--existing-tenant <id>` | Agrega un inquilino dado de alta a esa comprobación (repetible). Un inquilino que no figure en ninguna parte no se comprueba |
| `--overwrite` | Reemplaza lo que difiere. No cambia `active` |
| `--reactivate` | Reactiva un inquilino suspendido |
| `--reactivate-provider <id>` | Reactiva un proveedor inactivo del catálogo (repetible) |
| `--allow-dual-role` | Admite un mismo cliente como solicitante y revisor (rompe la separación de funciones) |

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
| `lambda_authorizer`, `pre_token_generation`, `api_sessions`, `gdpr_purge`, `composer` | sí | sí, con `HANDLER` |
| `step_dispatch` | incluido, pero todavía no está implementado | igual |
| Inferencia (`preprocess`, `ocr`, `field-extraction`, `face-match`) | no | no: no tienen manejador en `lambda_handlers` y ningún artefacto incluye el extra `cv` |
