# ADR-0024 — Destrucción automática de la clave del comercio dado de baja y protocolo `closing`

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [ADR-0020](0020-alta-de-inquilinos-como-operacion-del-paquete.md) · [ADR-0023](0023-segunda-base-de-firestore-para-la-plataforma-en-google.md) · [ADR-0019](0019-cifrado-de-campos-propio-en-aws.md) · [ADR-0022](0022-cifrado-de-campos-propio-en-google.md) · [12 — Retención y borrado](../12-retencion-y-borrado.md) |

## Contexto

La baja de un comercio termina destruyendo su material de clave (*crypto-shredding*). Mientras quedan expedientes bajo retención legal la clave se conserva, y alguien tenía que acordarse de repetir la baja años después. Además, la baja se podía pedir sobre un comercio que seguía operando, y nada cerraba la API a un comercio que ya no debía operar.

El alta de comercios no puede escribir en la base de operación de Google ([ADR-0023](0023-segunda-base-de-firestore-para-la-plataforma-en-google.md)), y la purga no puede escribir la configuración de plataforma. La decisión tiene que respetar ese reparto.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| Destruir la clave es irreversible | Ninguna condición dudosa puede terminar en destrucción |
| La baja no puede depender de que una persona vuelva años después | El barrido tiene que poder completarla |
| Hay peticiones en vuelo y el comercio se puede reactivar | Hace falta un protocolo entre la purga y la API, sin transacción entre ambas |
| El alta y la purga escriben en lugares distintos | La anulación de una baja no puede exigir que el alta escriba en la base de operación |

## Opciones consideradas

### Opción A — Destrucción solo manual

**A favor**
- Nada destruye claves sin una persona.

**En contra**
- La clave de un comercio que ya no existe se conserva sin plazo si nadie repite la baja.

### Opción B — Cierre automático con condiciones y marca `closing`

**A favor**
- La baja pedida se completa sola cuando deja de haber razones para conservar la clave.

**En contra**
- Una destrucción irreversible ocurre sin intervención en ese momento; el protocolo tiene que ser correcto.

### Opción C — Marca de fecha programada en la configuración del comercio

**A favor**
- Un solo lugar de verdad.

**En contra**
- La purga tendría que escribir la configuración de plataforma, lo que rompe la separación de ADR-0023.

## Decisión

Se adopta la opción B.

- **Suspensión.** `provision.py suspend` deja `active: false` y `suspension_id` (la revisión de la foto leída, sin marca de hora, para que la huella del plan sea estable). Reactivar elimina `suspension_id`. Un comercio suspendido no puede iniciar, subir, enviar documento, prueba de vida ni selfie, decidir ni revisar (403 `OG_TENANT_SUSPENDED`). El aviso de fin de relación, la purga y el vencimiento siguen permitidos.
- **La baja exige suspensión.** Pedirla (`shred_tenant_key`) sobre un comercio activo se rechaza sin escribir nada. El pedido deja una constancia `pending` con el `suspension_id` vigente en la base de operación. Si el comercio se reactiva, la constancia queda anulada: no coincide con ninguna suspensión posterior. La baja es del comercio entero: un pedido con `session_id` se rechaza sin escribir nada.
- **Cuatro condiciones para destruir**, iguales para el pedido repetido y para el barrido: constancia `pending` con el `suspension_id` vigente; `active` es `false`; la baja se pidió hace al menos 2 horas; nada quedó sin purgar y no existe ningún expediente `DECIDED`, `RETAINED` ni `BLOCKED`. Por lo tanto, el primer pedido nunca destruye la clave.
- **Secuencia:** (1) purgar lo no decidido; (2) soltar y volver a tomar el cerrojo de la purga; (3) guardar `closing`; (4) releer la configuración y las sesiones, y volver a `pending` si algo cambió; (5) destruir la clave y guardar `completed`.
  - **Nota del 2026-12-24.** La purga lee cada estado con tope, así que la de lo no decidido puede necesitar más de una pasada. `closing` no se escribe mientras quede algo sin purgar: antes se comprueba con una lectura de una sesión por estado.
- **La API** lee primero `active` y después la constancia, con lecturas consistentes, y rechaza `closing` y `completed`. Con ese orden, si la API vio al comercio reactivado, o bien ve `closing`, o bien la purga relee la configuración después y ve la reactivación.
- **Un `closing` huérfano** se retoma si el comercio sigue suspendido con el mismo `suspension_id`. Si el comercio está activo y la clave existe, pasadas 7 horas la constancia vuelve a `pending` (que queda anulada). El margen supera la duración máxima del trabajo de purga.
- Una constancia `completed` no se reemplaza nunca.
- **Con la clave ya destruida**, una constancia `pending` o `closing` nunca se reemplaza ni vuelve a `pending`: se repite la destrucción (completa la que haya quedado a medias) y pasa a `completed`, sea cual sea el `suspension_id` y aunque el comercio figure activo. La API queda cerrada.
- Un error de dominio o de configuración al completar la baja no tumba el barrido: la baja queda sin cerrar y el resultado lo informa en `offboarding_error`. Los trabajos de ambas nubes lo tratan como purga incompleta: lo ya purgado se conserva, pero la función de AWS falla y el trabajo de Google termina con código distinto de 0.

## Consecuencias

### Positivas

- La baja se completa sola y la clave no se destruye con un comercio activo.
- Cierra la API a los comercios suspendidos en ambas nubes.

### Negativas

- **No hay ventana de arrepentimiento.** En AWS las claves del comercio se borran de `keystore` en el acto, y en Google se programa la destrucción en KMS, pero las claves envueltas ya se borraron: cancelar la destrucción en KMS no recupera nada.
- La destrucción puede ocurrir en un barrido, sin una persona presente. Suspender y pedir la baja son los dos actos que la autorizan.
- **Constancia falsificada o borrada.** La API escribe y borra en el almacén donde consta la baja. Comprometida, puede: (a) crear una constancia `pending` con un `requested_at` falso y antiguo, que **anula la espera de 2 horas**; destruye la clave en la pasada siguiente, pero solo si el comercio está suspendido con ese `suspension_id` (la API no escribe la configuración) y no quedan expedientes decididos, retenidos ni bloqueados ni fallos de purga; (b) crear una constancia `completed` falsa, que **cierra la API de un comercio activo** y hace que una baja legítima se omita sin aviso, porque `completed` no se reemplaza; (c) borrar la constancia y anular una baja pedida. El código no detecta ninguno de los tres casos. El riesgo se acepta.
- El comercio suspendido tiene que seguir en `OG_TENANT_IDS` para que el barrido lo recorra.
- En Google el informe y el cierre no corren hasta encender `enable_retention_sweep`; la baja se completa repitiendo el pedido.

### Qué no garantiza

- Que una petición que pasó la comprobación antes de la suspensión no escriba después: las 2 horas agotan las que están en vuelo, y la relectura descarta el cierre si aparece una sesión.
- **Carrera tras vencer el cerrojo.** El puerto de idempotencia no tiene escritura condicionada. Si una pasada se detiene más que la duración del cerrojo (300 s) entre leer `pending` y devolver la constancia a `pending`, puede devolverla mientras otra pasada, que ya releyó, está por destruir la clave. Si además el comercio se reactivó en ese intervalo, la API lo atiende hasta que termine la destrucción y se guarde `completed`.
  - **Nota del 2026-12-24.** La carrera descrita arriba queda cerrada con la escritura condicionada: `pending` y `closing` solo se escriben si la constancia sigue siendo la que se leyó, y cada `closing` lleva un `closing_id` aleatorio. Además, justo antes de destruir se relee la constancia y la clave solo se destruye si sigue siendo el `closing` propio. `completed` sigue siendo incondicional. Quedan los residuales siguientes.
- **Destrucción tras una reactivación.** Una pasada detenida entre la última relectura y la destrucción, mientras el comercio se reactiva y otra pasada limpia la constancia, destruye la clave. La limpieza exige 7 horas desde el `closing`: en Google el tiempo máximo por defecto de la purga (6 horas) lo impide, pero `purge_timeout_seconds` es configurable. Hay una variante sin esas 7 horas, anterior a este cambio: si el comercio se reactiva entre la relectura de su configuración y la destrucción, la clave se destruye igual, aun con el cerrojo vigente; la constancia sigue en `closing`, de modo que la API queda cerrada y la pasada termina en `completed`.
- **API cerrada a un comercio reactivado.** Dos pasadas cruzadas pueden dejar `closing` en un comercio reactivado. La API queda cerrada hasta que un barrido posterior lo limpie. 7 horas desde el último `closing` es el mínimo, no el máximo: en AWS el barrido es diario por defecto (hasta unas 31 horas); con los barridos apagados, como en Google, dura hasta una purga manual. La clave se conserva y la baja queda anulada. Remedio para quien opera: una purga manual del comercio, pasadas esas 7 horas.
- **Respuesta perdida al escribir la constancia.** Si la escritura condicionada entra pero se pierde la respuesta, en Firestore un reintento puede devolver que no se escribió y en DynamoDB el error puede propagarse con la constancia ya escrita. No se destruye la clave, pero una sola pasada puede dejar `closing` y la API cerrada, con el mismo remedio.
- **Convivencia de versiones en un despliegue.** Una pasada de la versión anterior escribe sin condición: mientras convivan, la carrera sigue abierta.
- Que la destrucción en KMS haya terminado cuando se guarda `completed`: rige el plazo que fije Terraform en cada entorno.

## Criterios de revisión

- El titular pide una ventana de arrepentimiento antes de destruir.
- La API deja de necesitar escritura sobre el almacén de idempotencia y se puede separar la constancia.
- Aparece una ruta de la API que no pase por la comprobación del estado del comercio.

## Referencias

- [12 — Retención y borrado](../12-retencion-y-borrado.md)
