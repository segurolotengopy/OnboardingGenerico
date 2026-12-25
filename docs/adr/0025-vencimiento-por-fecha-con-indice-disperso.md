# ADR-0025 — Vencimiento por fecha con un índice disperso por comercio

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-25 |
| Decisores | Titular del producto (decisión del 25/12/2026) y arquitectura de plataforma |
| Documentos relacionados | [ADR-0005](0005-aislamiento-multitenant-en-capas.md) · [03 — Modelo de dominio](../03-modelo-de-dominio.md) · [12 — Retención y borrado](../12-retencion-y-borrado.md) |

## Contexto

Un alta que no llegó a decidirse vence en la fecha de su sesión. El barrido de vencimiento busca las candidatas con el listado por estado, que ordena por fecha de creación y no filtra por vencimiento. Por eso lee una ventana y, si se llena, otra que rota entre corridas: las altas todavía vigentes pueden tapar a las vencidas y atrasar su vencimiento varias corridas. Además, un registro ilegible que solo alcanza la rotación la detiene.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| Lo vencido tiene que vencer aunque haya muchas altas vigentes | La búsqueda debe filtrar y ordenar por la fecha de vencimiento |
| El núcleo no conoce el modelo físico ([ADR-0001](0001-arquitectura-hexagonal-multinube.md)) | El puerto expresa una operación de dominio, implementable en AWS, en Google y en memoria |
| El aislamiento por comercio ([ADR-0005](0005-aislamiento-multitenant-en-capas.md)) | El comercio va en la clave del índice o en la ruta, por igualdad exacta |
| Un registro dañado no puede bloquear a los demás ni pasar inadvertido | La operación no puede depender de decodificar cada registro, y el trabajo tiene que fallar |
| Costo cercano a cero | El índice solo contiene lo que puede vencer y proyecta solo claves |

## Opciones consideradas

### Opción A — Ampliar la ventana de lectura

**A favor**
- No cambia el modelo de datos ni la infraestructura.

**En contra**
- Solo desplaza el problema: con suficientes altas vigentes, lo vencido vuelve a quedar tapado.
- Cada corrida lee más sesiones que no vencen.

### Opción B — Índice por estado y fecha de vencimiento

**A favor**
- Permite filtrar por fecha dentro de cada estado.

**En contra**
- Exige tres consultas por comercio, una por estado vencible.
- El índice se reescribe en cada transición entre esos estados.

### Opción C — Índice disperso por comercio y fecha de vencimiento

**A favor**
- Una sola consulta, ordenada por vencimiento, que no lee altas vigentes.
- Solo están en el índice las sesiones en un estado que puede vencer.

**En contra**
- Suma un índice secundario en AWS y un campo de consulta en Google.
- Un índice de AWS es eventualmente consistente.

## Decisión

Se adopta la opción C.

1. **Operación de dominio que devuelve posiciones.** `SessionRepository.list_overdue` entrega la fecha de vencimiento y el identificador de las altas vencidas de un comercio, por fecha e identificador, y no la sesión. El caso de uso relee cada una y vuelve a comprobar que sigue vencida. Así, un registro ilegible se salta solo: si la operación devolviera sesiones, uno ya vencido quedaría siempre a la cabeza y bloquearía al comercio.
2. **Índice disperso con el comercio en la clave.** En AWS, `GSI5` (`KEYS_ONLY`) con `TENANT#<tid>#OVERDUE` como clave de partición; en Google, el campo `expiry_due_at` de la colección del comercio, con el índice automático de un campo. Ambos se escriben solo mientras el estado puede vencer.
3. **Los trámites trabados quedan fuera del índice.** Su plazo se cuenta desde el último evento de auditoría, que puede escribirse sin guardar la sesión; indexarlos exigiría cambiar todas esas escrituras. Siguen con el recorrido por estado y cursor.

Además:

- **Tope de 500 vencimientos por comercio y corrida:** se mantiene (decisión del titular).
- **Registro ilegible:** el barrido vence todo lo demás, termina todos los comercios y después termina en error. El aviso lleva el comercio y un código, sin identificadores ni contenido (decisión del titular).

## Consecuencias

### Positivas

- Una vencida no queda detrás de altas vigentes.
- Desaparecen la ventana que rota y su cursor para las altas por vencer.

### Negativas

- El índice no quita el tope: si se abandonan más de 500 altas de un comercio por corrida (48 000 al día, con una corrida cada 15 minutos), el atraso crece y queda avisado.
- La purga toma 500 incompletas por estado y pasada: es un cuello posterior, que esta decisión no cambia.
- Un registro ilegible hace fallar el trabajo en cada corrida hasta que se corrija o se elimine, y ocupa una de las lecturas de la corrida (tope de 5000 por comercio).
- Con el retraso del índice de AWS, una sesión recién vencida puede esperar a la corrida siguiente.
- Costo, consultado el 25/12/2026. Nada se cobra hasta desplegar.
  - **AWS, us-east-1:** USD 0,625 por millón de escrituras y USD 0,25 por GB-mes después de 25 GB ([lista oficial de precios](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonDynamoDB/current/us-east-1/index.json), publicada el 10/12/2026). Entrar y salir del índice cuesta una escritura cada vez; si las claves no cambian, nada ([documentación de índices secundarios](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.html)). Estimación: 2 escrituras por alta, unos USD 1,25 por millón de altas; volver de `PROCESSING` a `AWAITING_SUBJECT` suma 2. **Sin confirmar:** si una transacción duplica también la escritura del índice; en ese caso serían unos USD 2,50.
  - **Firestore, Iowa:** USD 0,000205479 por GiB-hora, unos USD 0,15 por GiB-mes ([precios](https://cloud.google.com/firestore/pricing)). El índice no suma escrituras cobradas. Cada vencida cuesta una lectura más, al releerla.
  - Otras regiones: sin consultar.

### Neutras

- El cambio amplía el ADR-0005 (un índice más con el comercio en la clave) y no contradice ningún ADR.
- No requiere permisos nuevos: el rol del barrido ya puede consultar los índices de la tabla.

## Criterios de revisión

- El aviso de tope de sesiones por corrida se repite en una nube real.
- La duración de una corrida con 500 vencimientos se acerca al límite de tiempo del trabajo.
- El consumo facturado del índice difiere de la estimación.

## Referencias

- [Lista de precios de DynamoDB en us-east-1](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonDynamoDB/current/us-east-1/index.json) (consultada el 25/12/2026)
- [Índices secundarios globales de DynamoDB](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/GSI.html) (consultada el 25/12/2026)
- [Precios de Firestore](https://cloud.google.com/firestore/pricing) (consultada el 25/12/2026)
- [03 — Modelo de dominio](../03-modelo-de-dominio.md) §4
