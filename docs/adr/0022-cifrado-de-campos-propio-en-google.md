# ADR-0022 — Cifrado de campos en Google: el mismo de AWS, con claves por inquilino en Firestore envueltas por Cloud KMS

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [ADR-0019](0019-cifrado-de-campos-propio-en-aws.md) · [ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md) · [ADR-0005](0005-aislamiento-multitenant-en-capas.md) · [06 — Criptografía](../06-criptografia-y-gestion-de-claves.md) · [12 — Retención y borrado](../12-retencion-y-borrado.md) |

## Contexto

En el adaptador de Google, `encrypt_item`, `decrypt_item` y `derive_key` no están implementados: el diseño sobre Tink no llegó a existir, porque Tink cubre el cifrado de sobre pero no la firma del registro completo, y Cloud KMS no deriva claves deterministas. Sin eso no se pueden guardar datos personales en Google.

[ADR-0019](0019-cifrado-de-campos-propio-en-aws.md) resolvió el mismo problema en AWS con un cifrador propio (`AesGcmFieldCipher`) que solo depende de la nube para obtener la clave del inquilino, pero su alcance es AWS.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| El cifrado con `tenant_id` como dato asociado es el control primario de aislamiento, y en Google no hay alcance por inquilino en el plano de datos | Hace falta en Google antes de guardar datos personales |
| El formato de los datos cifrados es difícil de cambiar | Desde el primer dato cifrado, el formato queda fijo |
| Criptografía propia | Cada formato adicional es más código que revisar |
| Destrucción de datos al dar de baja a un inquilino | La clave debe poder destruirse de forma definitiva |

## Opciones consideradas

### Opción A — Cifrado de sobre con Tink y firma de registro propia

**A favor**
- El cifrado de sobre es el de una biblioteca del proveedor.

**En contra**
- La firma del registro y las claves deterministas habría que escribirlas igual.
- Dos formatos persistidos, uno por nube, y más superficie que revisar.

### Opción B — Una llamada a Cloud KMS por operación, o una clave envuelta por registro

**A favor**
- Sin claves de inquilino en memoria.

**En contra**
- Coste y latencia por operación; la clave por registro no permite destruir de una vez la clave de un inquilino.

### Opción C — El cifrador de AWS, con la clave del inquilino en Firestore envuelta por Cloud KMS

**A favor**
- Un solo formato (`og-aead-v1`) y un solo cifrador en las dos nubes, ya probado.
- Solo cambia el origen de las claves.

**En contra**
- El formato y la firma de registro son propios.

## Decisión

Se adopta la opción C. En Google se cifra con `AesGcmFieldCipher` (AES-256-GCM campo a campo, clave por registro derivada con HKDF, firma del registro; `tenant_id`, el identificador del registro y el nombre del campo como datos asociados; formato `og-aead-v1`). El proveedor de claves es `FirestoreKeyProvider`:

- Cada versión de la clave de inquilino (256 bits) se guarda en `tenants/{t}/keys/{version}`, envuelta por Cloud KMS con `cryptoKeys/tenant-<t>` del llavero de la plataforma y con el inquilino como dato autenticado adicional.
- A diferencia de AWS, **todos los inquilinos usan su propia llave de KMS**, no solo los del plan dedicado: es lo que aprovisiona Terraform, y la identidad de ejecución no tiene permiso sobre la llave de plataforma, que queda para el cifrado en reposo de los servicios gestionados. El proveedor nunca envuelve con ella ni programa su destrucción.
- El plan dedicado conserva de ADR-0019 la vigencia máxima en caché de 60 s y la comprobación de coherencia: un `tier` dedicado que falte en `OG_DEDICATED_KEY_TENANTS` es un error.
- La destrucción escribe primero una lápida, borra las versiones de Firestore y programa la destrucción de todas las versiones de la llave de KMS del inquilino.
- `is_shredded` significa «irrecuperable por lápida y claves borradas»: responde que sí aunque la destrucción en KMS haya fallado. Esa destrucción se completa repitiendo `shred_tenant_key`. El orden, la lápida primero, es deliberado.

Respecto de [ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md) no se sustituye nada: para Google ya exigía una caché con carga atómica, y se usa la misma del núcleo, sin una caché adicional. Lo que se abandona es el diseño sobre Tink, que no figuraba como decisión de un ADR.

La recuperación a un punto en el tiempo de Firestore sigue **apagada**: con ella encendida, una clave destruida podría restaurarse.

### Una llave de KMS por inquilino, también en el plan estándar

Decisión del titular del 23/12/2026. Es una **diferencia deliberada con AWS**, donde solo el plan dedicado tiene llave propia (ADR-0019) y los demás comparten la de la plataforma.

- **Motivo:** mejor aislamiento (el permiso y la destrucción recaen sobre la llave de un solo inquilino) y una baja más limpia (se destruye su llave sin tocar la de nadie más).
- **Coste:** Google publica unos USD 0,06 al mes por versión de clave de software, más las operaciones ([precios de Cloud KMS](https://cloud.google.com/kms/pricing), consultado el 23/12/2026). Con rotación automática, cada versión activa cuenta.
- **Cómo se desharía:** el proveedor elegiría la llave según el plan (una compartida de inquilinos, distinta de la de plataforma, para el estándar), Terraform crearía llaves propias solo para el plan dedicado y cada inquilino estándar tendría que rotar su clave para quedar envuelta por la llave compartida, con las versiones anteriores aún legibles hasta volver a cifrar los datos. Las llaves de KMS ya creadas no se pueden borrar; solo destruir sus versiones.

> **Nota (2026-12-23).** Las claves de inquilino envueltas siguen en la base de operación. La configuración de plataforma pasa a una segunda base de Firestore ([ADR-0023](0023-segunda-base-de-firestore-para-la-plataforma-en-google.md)); esta decisión no cambia.

## Consecuencias

### Positivas

- Un solo formato y un solo cifrador en las dos nubes.
- Destruir la clave de un inquilino deja sus datos ilegibles en todas las instancias pasado el plazo de caché (300 s como máximo; 60 s en el plan dedicado).

### Negativas

- Código criptográfico propio, como en ADR-0019, y la clave del inquilino está en memoria durante el plazo de caché.
- Desde el primer dato cifrado, el formato queda fijo.
- Cloud KMS no destruye de inmediato: programa la destrucción y la versión es restaurable durante la ventana configurada.
- Las llaves de tenant tienen rotación automática en Cloud KMS; destruir sus versiones no retira esa programación.
- Un inquilino sin llave de KMS aprovisionada no puede cifrar.
- Los datos de Firestore que guardan las claves son críticos: sin recuperación a un punto en el tiempo, un borrado accidental es irreversible.

### Neutras

- La rotación de la clave de inquilino es manual y conserva las versiones anteriores.
- La destrucción exige permisos de administración sobre la llave del inquilino, que hoy tiene la identidad de purga y no la de ejecución.

### Solo se confirma con un proyecto real

- Permisos efectivos de cada identidad sobre las llaves del inquilino.
- Contención de las transacciones de Firestore sobre la lápida y las versiones.
- Comportamiento de la destrucción programada y de la rotación automática en Cloud KMS.

## Criterios de revisión

- El proveedor publica un paquete oficial de Python para el cifrado de base de datos en Google.
- Se publica un fallo de seguridad en las primitivas de `cryptography` usadas aquí.
- El coste de una llave de KMS por inquilino deja de ser aceptable para los inquilinos no dedicados.

## Referencias

- [06 — Criptografía y gestión de claves](../06-criptografia-y-gestion-de-claves.md)
- [ADR-0019](0019-cifrado-de-campos-propio-en-aws.md)
- [ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md)
