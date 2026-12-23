# ADR-0020 — El alta de inquilinos es una operación del paquete y el plano de control enumera inquilinos

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [ADR-0005](0005-aislamiento-multitenant-en-capas.md) (excepción acotada) · [ADR-0007](0007-registro-de-capacidades-dirigido-por-especificacion.md) · [03 — Modelo de dominio](../03-modelo-de-dominio.md) · [16 — Despliegue en AWS](../16-guia-de-despliegue-aws.md) |

## Contexto

Dar de alta un inquilino exige escribir su configuración, sus concesiones, sus vínculos de capacidad, filas del catálogo y, a veces, una especificación de flujo. Una especificación `GLOBAL` o una fila de catálogo pueden cambiar lo que resuelven **otros** inquilinos. Para comprobarlo antes de escribir hace falta conocer a todos, y [ADR-0005](0005-aislamiento-multitenant-en-capas.md) asume que cada operación recibe el `tenant_id` y que nadie los enumera. `Scan` está denegado por IAM.

Además, [ADR-0007](0007-registro-de-capacidades-dirigido-por-especificacion.md) (regla 3) exige auditar los cambios del catálogo y hoy nada lo hace.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| Ningún cambio de plataforma puede dejar sin servicio a un inquilino que funciona | Hay que evaluar a todos antes y después |
| Aislamiento por inquilino en cada operación de ejecución | La API no puede recibir lectura ni escritura de plataforma |
| `Scan` denegado | La lista de inquilinos debe estar escrita en algún sitio |
| Dos operadores a la vez, o un corte a mitad | Hace falta control de concurrencia y una operación repetible |
| Trazabilidad | Cada cambio debe dejar constancia de quién y qué |

## Opciones consideradas

### Opción A — Script de operación que escribe directamente en las tablas

**A favor**
- Poco código.

**En contra**
- No conoce a todos los inquilinos ni puede simular; duplica las reglas de resolución fuera del núcleo.

### Opción B — API administrativa

**A favor**
- Un único punto de entrada remoto.

**En contra**
- El rol de la API tiene denegada la escritura en `PLATFORM#*` y `SPEC#*`; exponerla debilita ese control.

### Opción C — Caso de uso del paquete con un puerto de aprovisionamiento propio

**A favor**
- Las reglas de resolución son las mismas que en ejecución y se prueban con dobles.
- El puerto se construye aparte del contenedor de ejecución.

**En contra**
- El operador necesita un rol propio con permisos sobre la plataforma.

## Decisión

Se adopta la **opción C**. El puerto `ProvisioningRepository` es de **plano de control**: lee una foto completa de todos los inquilinos y aplica un conjunto de cambios. Es una **excepción acotada a ADR-0005**: enumera inquilinos y no recibe `tenant_id` en cada operación. La excepción vale solo para ese puerto y para el operador; `Container` no lo expone.

Se fija además:

- **Directorio de inquilinos** (`PLATFORM#TENANTS` / `TENANT#<id>`), escrito en la misma transacción que la configuración. La foto lo une con el mapa cliente→inquilino y con los ámbitos de las especificaciones publicadas.
- **Revisión** (`PLATFORM#PROVISIONING` / `REVISION`): cada transacción exige la revisión leída y la incrementa.
- **Registro de cambios encadenado** (`CHANGE#<revisión>`), solo de agregado, con el actor declarado, la huella del plan, los valores anteriores y nuevos de la configuración no secreta y el hash del cambio anterior. El actor (`declared_actor`) es declarativo: la identidad real es la del rol que ejecuta, que queda en CloudTrail.
- **Verificación al aplicar, de costo constante:** el ítem de revisión guarda el hash del último registro; antes de escribir se lee el `CHANGE#` de la revisión vigente y se comprueba que coincide con su propio hash, con ese hash y con la revisión, y que el número siguiente está libre. Si no, no se escribe. Un registro ajeno con un número mayor no estorba; lo informa la verificación completa.
- **Verificación completa** (`provision.py verify-chain`, solo lectura): recorre toda la cadena. Detecta un registro alterado, borrado o añadido por fuera, incluido uno antiguo que la verificación al aplicar no mira. **No detecta** una reescritura total de la cadena y la revisión, ni el borrado de los últimos registros con el ítem de revisión devuelto a uno anterior.
- **Procedimiento ante una ruptura:** ejecutar `verify-chain`; averiguar en CloudTrail quién modificó `PLATFORM#PROVISIONING`; revisar en la simulación que el estado guardado sea el esperado; y solo entonces aplicar con `--acknowledge-chain-break "<motivo>"` (sin datos personales). El registro nuevo guarda el motivo, el hash que se esperaba y el que se encontró, sin sobrescribir ningún registro; `verify-chain` lo lista como ruptura reconocida. Lo dañado antes sigue informándose.
- **Alcance de la negación de Terraform:** `META` y `GRANT#` viven bajo la partición del inquilino (`TENANT#<tid>`), fuera de la negación de escritura de plataforma (`PLATFORM#*` y `SPEC#*`). Que la API no pueda escribirlos depende de las políticas acotadas por inquilino, no de esa negación.
- **Simulación previa:** el plan compara la resolución de todos los inquilinos antes y después y solo bloquea lo que empeora. Escribir exige confirmar la huella del plan.
- **Regla de Bolivia (art. 32(II) del Instructivo UIF):** se bloquea que un inquilino `MIDDLEWARE` gane una clave ejecutable en Bolivia, también en el estado que dejaría un corte (catálogo escrito y el resto sin escribir): en ese caso hay que cambiar antes el emisor en una operación aparte, sin proveedores. Se eligió rechazar en vez de reordenar la escritura para no partir la transacción del inquilino ni cambiar la reanudación. Una situación ya existente se avisa sin bloquear a los demás, pero el alta de ese inquilino no se acepta hasta que la resuelva.
- **Ámbitos separados:** el alta publica en el ámbito del inquilino; publicar `GLOBAL` es una operación aparte.

**Nombres de proveedor en el pedido:** `providers` del alta solo admite `[A-Za-z0-9_.-]`, de modo que un nombre como `claude:primary`, válido en una especificación, no se puede vincular con esta operación. No genera divergencia: la ejecución elige el proveedor por el vínculo del inquilino (`resolve_provider`), no por el nombre que escribe la especificación, y la simulación usa esa misma regla.

No cubre: la creación de clientes de identidad, claves de API, planes de uso ni claves de cifrado, que siguen en Terraform o en el primer uso; ni la implementación en Google Cloud.

> **Nota (2026-12-23).** El adaptador de Google existe (`adapters/gcp/provisioning.py`) y cumple el mismo puerto. Los nombres de claves y la mención de `Scan`, `CloudTrail` y Terraform de este ADR describen AWS; el esquema de Google está en los docstrings de sus adaptadores y en [17 — Despliegue en Google](../17-guia-de-despliegue-gcp.md). La decisión no cambia.

> **Nota (2026-12-23).** En Google, todo lo que esta operación escribe vive en una base de plataforma aparte, que la API y la purga solo leen ([ADR-0023](0023-segunda-base-de-firestore-para-la-plataforma-en-google.md)). Además, `verify-chain` cambia en las dos nubes: un salto de numeración es siempre un problema, aunque el registro siguiente lleve una ruptura reconocida; esa ruptura solo dispensa de que el hash anterior coincida. Tras reconocer el borrado de un registro, `verify-chain` termina en 1 de forma permanente; aplicar cambios no queda bloqueado.

## Consecuencias

### Positivas

- Un cambio de plataforma que dejaría sin servicio a un inquilino se detecta antes de escribir.
- Cada cambio queda registrado.

### Negativas

- El operador del aprovisionamiento puede leer la configuración de todos los inquilinos.
- La cadena no detecta una reescritura total ni el borrado de los últimos registros con ajuste de la revisión.
- Una alteración de un registro antiguo solo se ve al ejecutar `verify-chain`.
- Los métodos de aprovisionamiento de los adaptadores que no pasan por este puerto no incrementan la revisión.
- La foto completa crece con el número de inquilinos.

### Neutras

- El registro de flujos se carga una vez por proceso: tras publicar hay que renovar la función de la API.

## Criterios de revisión

- Que la foto completa supere el tiempo de ejecución aceptable para un operador (más de un minuto).
- Que se necesite dar de alta inquilinos por una API remota.
- Que el adaptador de Google Cloud necesite el mismo puerto y no pueda implementarlo.

## Referencias

- [ADR-0005](0005-aislamiento-multitenant-en-capas.md)
- [ADR-0007](0007-registro-de-capacidades-dirigido-por-especificacion.md)
- [05 — Multitenancy y aislamiento](../05-multitenancy-y-aislamiento.md)
