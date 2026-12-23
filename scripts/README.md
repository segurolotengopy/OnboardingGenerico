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

- Escribe el catálogo de capacidades y los vínculos del inquilino (según los pasos de la especificación), los permisos de los clientes y de `svc-gdpr` (`tenant:purge`), la especificación validada y la configuración, en ese orden.
- Sin `--apply` no escribe. Repetirlo con los mismos datos no cambia nada.
- Si algo ya existe y es distinto (`difiere`), no escribe ningún ítem; `--overwrite` lo reemplaza. Lo marcado como `bloqueado` (una versión ya publicada, o la cobertura del catálogo de plataforma) no se reemplaza nunca.
- No crea claves ni llama a KMS.
- **No escribe el vínculo cliente → inquilino** (`PLATFORM#CONFIG` / `KEY#cognito/clients/<cliente>/tenant_id`): el paquete todavía no tiene un adaptador para eso. Sin ese ítem, Cognito no emite token. El script lo lista como pendiente, junto con `OG_TENANT_IDS` y, en los planes dedicados, `OG_DEDICATED_KEY_TENANTS`.

## Empaquetado de las funciones Lambda

**Funciones zip** (firmadas, ADR-0018). La versión de Python y la arquitectura salen del módulo de Terraform `aws/compute`:

```bash
python scripts/build_lambda_zip.py --output dist/lambda/onboarding-aws.zip
```

El mismo zip sirve a todas; el `handler` de cada función es `onboarding_generico.handlers.aws.lambda_handlers.<nombre>`. El zip se firma antes de publicarlo (guía de despliegue en AWS, sección 4.5.1). Las versiones de las dependencias no están fijadas: con las mismas dependencias el zip es idéntico byte a byte, pero dos descargas en fechas distintas pueden diferir.

**Funciones de imagen** (`deploy/docker/Dockerfile.lambda`). `HANDLER` es el nombre de la función en `lambda_handlers`:

```bash
docker build --platform linux/amd64 -f deploy/docker/Dockerfile.lambda \
    --build-arg HANDLER=api_sessions -t onboarding-generico/lambda:local .
```

La imagen instala solo el extra `aws`: no incluye las bibliotecas de visión artificial.
