# ADR-0019 — Cifrado de campos propio en AWS: AES-256-GCM con clave por inquilino protegida por KMS

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md) (sustituido en lo relativo al llavero de AWS) · [ADR-0005](0005-aislamiento-multitenant-en-capas.md) · [06 — Criptografía](../06-criptografia-y-gestion-de-claves.md) · [12 — Retención y borrado](../12-retencion-y-borrado.md) |

## Contexto

[ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md) preveía el hierarchical keyring y el AWS Database Encryption SDK (DB-ESDK). No hay un DB-ESDK utilizable desde Python para este proyecto, así que el adaptador de AWS no tenía cifrado de campos.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| El cifrado con `tenant_id` como dato asociado es el control primario de aislamiento | Hace falta en AWS antes de guardar datos personales |
| Criptografía propia | El código de cifrado pasa a ser responsabilidad del proyecto |
| Cuotas y coste de KMS | No se puede llamar a KMS en cada operación |
| Destrucción de datos al dar de baja a un inquilino | La clave debe poder destruirse de forma definitiva |

## Opciones consideradas

### Opción A — AWS Database Encryption SDK

**A favor**
- Formato mantenido por el proveedor, con firma de registro y beacons.

**En contra**
- No hay una vía utilizable desde Python para este proyecto.

### Opción B — Una llamada a KMS por operación, o una clave envuelta por registro

**A favor**
- Sin claves de inquilino en memoria.

**En contra**
- Coste y latencia por operación; la clave por registro no permite destruir de una vez la clave de un inquilino.

### Opción C — Una CMK de KMS por cada inquilino

**A favor**
- Aislamiento y revocación por política en todos los inquilinos.

**En contra**
- Coste por clave para inquilinos que no lo necesitan.

### Opción D — AES-256-GCM propio con clave versionada por inquilino protegida por KMS

**A favor**
- Usa primitivas de una biblioteca mantenida (`cryptography`); sin una llamada a KMS por operación: la versión vigente y cada versión leída se cachean por separado, así que hay una llamada por cada entrada y plazo de caché.

**En contra**
- El formato y la firma de registro son propios.

### Opción E — `aws-cryptographic-material-providers` (hierarchical keyring)

**A favor**
- Paquete del proveedor con el keyring jerárquico que preveía ADR-0006.

**En contra**
- Arrastra `DafnyRuntimePython` y `cryptography`: peso muerto en el paquete de Lambda.
- Da el llavero, no el cifrado y la firma de registro del DB-ESDK, que habría que escribir igual.

## Decisión

Se adopta la opción D. Cada inquilino tiene una clave de 256 bits versionada en `og-{env}-keystore`, envuelta por KMS con el contexto `{tenant, purpose}`. De ella se derivan con HKDF-SHA256 las claves de campo, firma, índice y envoltura. El registro se cifra campo a campo con AES-256-GCM y se firma con HMAC; `tenant_id`, el identificador del registro y el nombre del campo son datos asociados. La CMK es la de la plataforma, salvo para los inquilinos de `OG_DEDICATED_KEY_TENANTS`, que usan la suya. Un `tier` dedicado que falte en esa lista es un error, igual que una clave vigente envuelta con una CMK que no es la del plan: hay que rotarla. La clave de la plataforma nunca se programa para borrado.

Sustituye de ADR-0006 el llavero de AWS. Se mantienen el veto al `CachingCryptoMaterialsManager` y la carga atómica de la caché.

La recuperación a un punto en el tiempo de la tabla `keystore` se **apaga**: con ella encendida, una clave destruida podría restaurarse. Destruir la clave de un inquilino es definitivo.

## Consecuencias

### Positivas

- El núcleo sigue sin dependencias; `cryptography` solo se importa dentro de funciones de `adapters/`.
- Destruir la clave de un inquilino deja sus datos ilegibles en todas las instancias pasado el plazo de caché (300 s como máximo; 60 s con CMK dedicada).

### Negativas

- Código criptográfico propio. Se mitiga con primitivas de biblioteca, vectores de prueba y revisión independiente.
- La clave del inquilino está en memoria durante el plazo de caché.
- Reponer una versión anterior completa del mismo registro (firma incluida) no se detecta.
- La tabla `keystore` es crítica: sin recuperación a un punto en el tiempo, un borrado accidental es irreversible.
- El rol de ejecución es compartido, así que cualquier función con ese rol podría borrar claves.

### Neutras

- El formato almacenado se identifica como `og-aead-v1`. La rotación de claves es manual y conserva las versiones anteriores.

## Criterios de revisión

- El proveedor publica un paquete oficial de Python para el cifrado de base de datos.
- Se publica un fallo de seguridad en las primitivas de `cryptography` usadas aquí.
- Se necesita búsqueda sobre campos cifrados en producción.

## Referencias

- [06 — Criptografía y gestión de claves](../06-criptografia-y-gestion-de-claves.md)
- [ADR-0006](0006-hierarchical-keyring-en-lugar-de-cachingcryptomaterialsmanager.md)
