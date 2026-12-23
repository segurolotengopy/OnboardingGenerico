# ADR-0023 — Segunda base de Firestore para la configuración de plataforma en Google

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [ADR-0020](0020-alta-de-inquilinos-como-operacion-del-paquete.md) · [ADR-0022](0022-cifrado-de-campos-propio-en-google.md) · [ADR-0005](0005-aislamiento-multitenant-en-capas.md) · [17 — Despliegue en Google](../17-guia-de-despliegue-gcp.md) |

## Contexto

En Google, la cuenta de ejecución de la API y la de la purga tienen `roles/datastore.user` sobre la única base de Firestore. Un proceso comprometido podría concederse permisos, cambiar el mapa `sub`→inquilino, poner el emisor `MIDDLEWARE` o publicar flujos, y el registro encadenado de cambios no lo detectaría. En AWS esas escrituras están negadas a la aplicación. Firestore no ofrece IAM por colección ni por documento; sí permite condicionar un rol a una base de datos. Nada está desplegado en Google, así que no hay datos que migrar.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| El runtime necesita leer la configuración de plataforma en cada petición | Tiene que conservar la lectura |
| El runtime no debe poder cambiar lo que lo autoriza | La escritura tiene que quedar fuera de su identidad, por IAM |
| La unidad más fina de IAM en Firestore es la base de datos | Lo de solo lectura tiene que vivir en otra base |
| Coste | La cuota gratuita de Firestore cubre una sola base por proyecto |

## Opciones consideradas

### Opción A — Control solo en el código

**A favor**
- Sin infraestructura nueva.

**En contra**
- No protege contra un proceso comprometido, que es el caso que importa.

### Opción B — Segunda base de datos para la plataforma

**A favor**
- IAM niega la escritura al runtime sin cambiar los puertos ni el modelo de datos.

**En contra**
- Una base más que crear, cifrar y pagar; una variable de configuración más.

### Opción C — Un servicio intermedio que sirva la configuración

**A favor**
- Permite reglas por colección.

**En contra**
- Un servicio más, con su identidad, disponibilidad y latencia en cada petición.

## Decisión

Se adopta la opción B.

- **Base de plataforma** (`og-{env}-platform`, variable `OG_FIRESTORE_PLATFORM_DATABASE`): `platform_config`, `tenants/{t}/meta/config`, `tenants/{t}/grants`, `tenants/{t}/capabilities`, `catalog`, `flow_specs`, `platform_tenants`, `platform_provisioning` y `platform_provisioning_changes`.
- **Base de operación** (`OG_FIRESTORE_DATABASE`): sesiones, auditoría, idempotencia, bloqueos, revisiones y claves de inquilino envueltas (la API crea y la purga borra, sin contradecir [ADR-0022](0022-cifrado-de-campos-propio-en-google.md)).
- Con `OG_CLOUD_PROVIDER=gcp` la variable es obligatoria y distinta de la de operación. No hay valor por defecto: ocultaría el error.
- **El control es IAM.** La API y la purga tienen `roles/datastore.viewer` condicionado a la base de plataforma y `roles/datastore.user` condicionado a la de operación, ambos por igualdad exacta de `resource.name`. Un rol de Firestore sin condición anularía la separación; una prueba sobre Terraform lo impide. La prueba de arquitectura del código solo evita errores; no hay envoltorio de solo lectura.
- **Quién escribe la plataforma:** personas o un grupo de Google (`provisioning_operator_members`, con prefijo `user:` o `group:`), con `roles/datastore.user` condicionado a esa base. Se recomienda un grupo. No es una cuenta de servicio dedicada: así el registro de auditoría de Google muestra a la persona que hizo cada alta. La variable rechaza las cuentas de servicio, incluidas las de la API y la purga. La lista nace vacía.
- El mapa `sub`→inquilino sigue escribiéndolo Terraform, ahora en la base de plataforma.
- Las especificaciones publicadas guardan además `resolution_hash`: si los criterios no coinciden con su huella, no se usan. No resiste a quien recalcule ambas huellas; ahí protege IAM. AWS tiene la misma brecha y queda fuera de este ADR.

## Consecuencias

### Positivas

- Con la identidad de la API o de la purga no se pueden cambiar concesiones, mapa de clientes, catálogo, flujos ni el registro de cambios.

### Negativas

- **Riesgo residual:** la API sigue escribiendo sesiones, auditoría y claves de todos los inquilinos.
- Una base más; la cuota gratuita cubre solo una por proyecto y la otra se cobra por uso.
- La consola de Google no aplica las condiciones de IAM por base.
- Quien administra el proyecto (y quien aplica Terraform) sigue pudiendo escribir ambas bases.

### Neutras

- No cambia nada en AWS por esta decisión.

### Solo se confirma con un proyecto real

- Que una escritura en la base de plataforma se rechace con la identidad de la API y con la de la purga.
- La condición con `roles/datastore.viewer`: la documentación consultada el 23/12/2026 muestra el ejemplo con `roles/datastore.user`.
- La cuota de bases con CMEK y qué base recibe la cuota gratuita.
- Que la identidad que aplica Terraform pueda escribir el mapa de clientes.

## Criterios de revisión

- Firestore ofrece IAM por colección o por documento.
- El coste de la segunda base deja de ser aceptable.
- Se necesita que una cuenta de servicio (automatización) opere el alta.

## Referencias

- [Gestión de bases de datos de Firestore: permisos por base](https://cloud.google.com/firestore/native/docs/manage-databases#configure_per-database_access_permissions), consultado el 23/12/2026.
- [Cuotas y límites de Firestore](https://cloud.google.com/firestore/quotas), consultado el 23/12/2026.
