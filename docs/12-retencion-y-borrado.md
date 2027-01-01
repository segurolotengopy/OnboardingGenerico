# 12 — Retención y borrado

| Campo | Valor |
|---|---|
| **Estado** | Aprobado |
| **Versión** | 1.1.0 |
| **Última actualización** | 2026-08-21 |
| **Responsable** | Cumplimiento y arquitectura |
| **Audiencia** | Cumplimiento, arquitectura, SRE |
| **Documentos relacionados** | [00 — Índice](00-indice.md) · [03 — Modelo de dominio](03-modelo-de-dominio.md) · [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) · [11 — Cumplimiento normativo](11-cumplimiento-normativo.md) |

**Resumen ejecutivo.** La colisión entre el derecho de supresión y la obligación de conservación AML es aparente, y se resuelve con una decisión de arquitectura de datos: separar el **expediente KYC retenible** de los **datos biométricos minimizables**. El documento contiene la matriz operativa de retención por jurisdicción y clase de dato, el cómputo del plazo y quién lo dispara, el flujo de purga completo —TTL, ciclos de vida del almacén de objetos, borrado en lote, mutex distribuido y crypto-shredding— con su diagrama, y la verificación posterior. La regla que lo gobierna todo: el responsable fija el plazo y el middleware lo implementa, no lo elige.

---

## 1. Las tres afirmaciones que gobiernan este documento

1. **La colisión entre retención AML y derecho de supresión es aparente, no real.** El GDPR la resuelve, pero la resolución hay que implementarla correctamente, y la implementación correcta es una decisión de **arquitectura de datos**, no de redacción legal.
2. **La política la fija el responsable, no el middleware.** Seleccionar unilateralmente el plazo de conservación es decidir sobre medios esenciales del tratamiento, con riesgo de reclasificación a corresponsable.
3. **Ni el TTL de DynamoDB ni el de Firestore sirven como mecanismo de borrado garantizado.** Ambos borran de forma diferida y no transaccional. La purga es un proceso explícito y verificable.

## 2. Clasificación de datos

Toda pieza de dato del sistema pertenece a exactamente una clase, y la clase determina su política de ciclo de vida.

| Clase | Contenido | Sensibilidad | Base de retención | Política por defecto |
|---|---|---|---|---|
| **`EXPEDIENTE_KYC`** | Datos del documento, imágenes del documento, resultado de la verificación, evidencia de auditoría (marca temporal, versión de modelo, umbrales aplicados, veredicto) | Alta | **Obligación legal AML** | 5–10 años según jurisdicción, **desde el fin de la relación** |
| **`BIOMETRICO`** | Selfie, **foto de referencia de liveness (`LIVENESS_REFERENCE`)**, frames de liveness, vídeo de sesión, **plantilla biométrica**, embeddings | **Categoría especial** | Consentimiento o art. 9.2 del GDPR | **Mínima posible.** Purga tras la decisión, salvo necesidad acreditada por el responsable |
| **`EVIDENCIA`** | Registro sellado del resultado de cada paso, sin la muestra biométrica | Alta | Con el expediente | Retención del expediente |
| **`AUDITORIA`** | Quién hizo qué, cuándo, sobre qué sesión. **Sin PII** | Media | Responsabilidad proactiva (art. 5.2) + bitácoras exigidas por CNBV | ≥ retención del expediente |
| **`OPERACIONAL`** | Logs de aplicación, métricas, trazas. **Sin PII por construcción**, salvo la IP de origen del registro de acceso (ver abajo) | Baja | Operación | 30–90 días |
| **`EFIMERO`** | Payloads intermedios, respuestas crudas de proveedor, artefactos de trabajo, claves de idempotencia | Variable | Ninguna | Horas a días |
| **`CONFIGURACION`** | Especificaciones de flujo, catálogo, configuración de tenant | Baja (sin PII) | Trazabilidad de qué proceso se aplicó | Mientras exista un expediente que la referencie |
| **`MATERIAL_CRIPTOGRAFICO`** | Branch keys, DEK envueltas, claves de índice | Crítica | Habilita el descifrado del expediente | Con el expediente; su destrucción **es** el borrado |

**Excepción: la IP de origen en el registro de acceso de la API (AWS).** El registro de acceso de la pasarela guarda la dirección IP de origen, que es un dato personal, con fines de seguridad y de atribución de ataques o abusos a su origen. Se guarda solo en ese registro, no en los registros de la aplicación, y en producción se conserva 90 días como máximo. Decisión del titular del proyecto (01/01/2027).

### 2.1 La distinción `EXPEDIENTE_KYC` / `BIOMETRICO` es la clave de todo

Es la separación que hace compatibles las dos obligaciones contradictorias. Se sostiene en un hecho normativo concreto:

> **La excepción de retención AML cubre lo *necesario*, no todo lo capturado.** La obligación AML exige conservar el **expediente de identificación**: documento de identidad, datos del titular, evidencia de la verificación practicada. **No exige, en general, conservar la plantilla biométrica ni el vídeo completo de la sesión de liveness.**

Consecuencia operativa: una solicitud de supresión de datos biométricos puede atenderse **afirmativamente** sin incumplir la obligación AML, porque lo que se conserva es el expediente, no el biométrico.

Es la diferencia entre dos respuestas a un titular:

| Respuesta | Sostenibilidad ante una autoridad |
|---|---|
| *"No podemos borrar nada porque la ley nos obliga a conservar."* | ❌ Indefendible |
| *"Hemos borrado sus datos biométricos y conservamos únicamente el expediente de identificación que la normativa de prevención de blanqueo nos obliga a mantener durante N años desde el fin de su relación."* | ✅ Correcta y defendible |

## 3. Matriz de retención por jurisdicción y tipo de dato

### 3.1 Plazos del expediente KYC

| Jurisdicción | Plazo | Cómputo | Fuente normativa | Verificación |
|---|---|---|---|---|
| **GAFI (estándar internacional)** | **≥ 5 años** | Desde la terminación de la relación comercial (expedientes DDC) o desde la transacción (registros de operaciones) | Recomendación 11 | ✅ |
| **Paraguay** | **5 años** | Desde la finalización de la relación comercial o la operación ocasional | Res. SEPRELAD 70/2019, arts. 42 y 43; Ley 1015/1997, art. 18 | ✅ |
| **México** | **10 años** (ampliamente citado) | Desde la terminación de la relación o la celebración de la operación | Disposiciones de carácter general del art. 115 LIC | ❌ <!-- PENDIENTE DE VERIFICAR: no confirmado en fuente primaria. La referencia apunta a la disposición 51ª y a la 62ª Septies. Verificar antes de configurar la política. --> |
| **Bolivia** | **10 años** para libros y documentos contables | Desde la fecha del último asiento contable | Ley 393, art. 34.III | ✅ para materia contable; ❌ para el expediente KYC <!-- PENDIENTE DE VERIFICAR: el plazo del expediente KYC está en el art. 66 del Instructivo UIF, al que remite su art. 39(VII), y ese artículo no fue recuperable. El suelo aplicable es el de 5 años del GAFI, vinculante vía GAFILAT. --> |
| **UE (AML)** | **5 años**, con posibilidad de extensión nacional hasta 10 | Desde el fin de la relación o la transacción ocasional | Directiva (UE) 2015/849, art. 40 | 🟡 |

### 3.2 Matriz operativa completa

| Dato | Bolivia | Paraguay | México | UE |
|---|---|---|---|---|
| **Expediente KYC** (documento, datos, evidencia de verificación) | 10 años ⚠️/❌ | **5 años** ✅ | 10 años ❌ | 5 años (hasta 10) 🟡 |
| **Plantilla biométrica** | Minimizar | Minimizar (dato sensible expreso) | Según instrucción del banco (base propia permitida tras validar contra registros oficiales) | Minimizar (art. 9) |
| **Vídeo de sesión / liveness** | Minimizar | Minimizar | Registro *"íntegro y sin ediciones"* en régimen no presencial 🟡 | Minimizar |
| **Logs de auditoría** (decisión, umbrales, versión de modelo) | Conservar con el expediente | Conservar con el expediente | **Bitácoras exigidas por CNBV** 🟡 | Conservar (responsabilidad proactiva, art. 5.2) |

### 3.3 Configuración resultante por defecto

Valores por defecto del sistema, que **el responsable puede modificar** dentro del rango legal:

```yaml
politica_retencion:
  jurisdicciones:
    BO:
      EXPEDIENTE_KYC: {años: 10, desde: FIN_RELACION}
      BIOMETRICO:     {politica: PURGAR_TRAS_DECISION}
      EVIDENCIA:      {años: 10, desde: FIN_RELACION}
      AUDITORIA:      {años: 11, desde: FIN_RELACION}
    PY:
      EXPEDIENTE_KYC: {años: 5, desde: FIN_RELACION}
      BIOMETRICO:     {politica: PURGAR_TRAS_DECISION}
      EVIDENCIA:      {años: 5, desde: FIN_RELACION}
      AUDITORIA:      {años: 6, desde: FIN_RELACION}
    MX:
      EXPEDIENTE_KYC: {años: 10, desde: FIN_RELACION}
      BIOMETRICO:     {politica: SEGUN_INSTRUCCION_RESPONSABLE, por_defecto: PURGAR_TRAS_DECISION}
      SESION_LIVENESS: {politica: SEGUN_INSTRUCCION_RESPONSABLE, nota: "régimen no presencial: registro íntegro"}
      EVIDENCIA:      {años: 10, desde: FIN_RELACION}
      AUDITORIA:      {años: 11, desde: FIN_RELACION}
    EU:
      EXPEDIENTE_KYC: {años: 5, desde: FIN_RELACION, extensible_hasta: 10}
      BIOMETRICO:     {politica: PURGAR_TRAS_DECISION}
      EVIDENCIA:      {años: 5, desde: FIN_RELACION}
      AUDITORIA:      {años: 6, desde: FIN_RELACION}
  transversales:
    OPERACIONAL: {dias: 90}
    EFIMERO:     {horas: 48}
```

Notas sobre los valores:

- La **auditoría se conserva un año más** que el expediente. Motivo: debe poder demostrarse que la purga del expediente ocurrió conforme a la política, y esa demostración vive en la auditoría.
- **`FIN_RELACION`, no fecha de captura.** Ver §5.
- El biométrico en México es el único caso con `SEGUN_INSTRUCCION_RESPONSABLE` como política nominal, porque la CNBV permite al banco construir bases propias. Aun así, el **valor por defecto es purgar**: el sobrecumplimiento es la posición segura y el responsable debe instruir activamente lo contrario.

## 4. La colisión y su resolución

### 4.1 El conflicto aparente

```mermaid
graph LR
    A["Titular ejerce derecho<br/>de supresión (art. 17 GDPR)"] --> C{"Colisión<br/>aparente"}
    B["Obligación AML de conservar<br/>5–10 años (GAFI R.11)"] --> C
    C --> D["Art. 17.3(b) GDPR:<br/>excepción por obligación legal"]
    D --> E["Resolución en tres piezas"]
    E --> F["1. Separar clases de dato"]
    E --> G["2. Bloquear, no borrar"]
    E --> H["3. Computar desde el fin<br/>de la relación"]
```

**Art. 17.3(b) del GDPR** exceptúa el derecho de supresión cuando el tratamiento sea necesario *"para el cumplimiento de una obligación legal que requiera el tratamiento de datos impuesta por el Derecho de la Unión o de los Estados miembros"*. La obligación de conservación AML es exactamente eso.

**Paraguay replica el mecanismo:** la Ley 7593/2025 prevé el derecho de supresión con respuesta en **30 días hábiles**, con **excepciones por obligación legal**.

### 4.2 Los tres límites de la excepción

**Límite 1 — La excepción cubre lo necesario, no todo lo capturado.**

Tratado en §2.1. La implementación es la separación de clases y la posibilidad de purgar `BIOMETRICO` sin tocar `EXPEDIENTE_KYC`.

> ⚠️ **Excepción a considerar: México.** La CNBV permite a los bancos construir bases biométricas propias y la reforma de 2026 exige bitácoras de auditoría, lo que puede justificar una retención biométrica mayor **por parte del banco**. Pero eso es una decisión del responsable, no del middleware — y en todo caso choca con la prohibición de transferir bases biométricas a terceros, lo que refuerza que la base debe residir bajo control del banco.

**Límite 2 — Bloqueo, no borrado, y no uso.**

La técnica correcta durante el período de retención obligatoria es el **bloqueo**: los datos se conservan, su tratamiento se restringe a la única finalidad de cumplir la obligación legal y atender requerimientos de autoridad, y se impide su uso comercial, analítico o de entrenamiento. La LFPDPPP mexicana ha usado tradicionalmente la figura de bloqueo previo a la supresión; el GDPR ofrece el equivalente en la **limitación del tratamiento (art. 18)**.

Implementación: el estado `BLOCKED` de la sesión ([03](03-modelo-de-dominio.md) §3.1), con estas propiedades técnicas:

| Propiedad | Implementación |
|---|---|
| Lectura solo para cumplimiento | El `AuthorizationPort` exige un `scope` específico (`compliance:read-blocked`) que la API normal del requirente no tiene |
| Cada acceso genera evento de auditoría de severidad elevada | El acceso a un expediente bloqueado no es rutina |
| Exclusión de agregados y analítica | Los procesos de métricas filtran por estado |
| Exclusión de cualquier conjunto de evaluación | Ver [08](08-ia-y-extraccion-semantica.md) §7.1 |
| Los datos biométricos ya no están | La purga selectiva ocurrió antes del bloqueo |

**Límite 3 — El reloj arranca al terminar la relación.**

Ver §5.

## 5. El cómputo del plazo

> **Los plazos AML se computan desde la finalización de la relación comercial, no desde el onboarding.** Una retención basada en "N años desde la captura" es **incorrecta en las cuatro jurisdicciones analizadas**.

Esto tiene una consecuencia arquitectónica fuerte: **el middleware no puede gestionar la retención de forma autónoma**, porque solo el requirente sabe cuándo termina la relación con su cliente final.

> ⚠️ **No debe usarse con expedientes reales todavía.** La purga respeta la retención (§5.3), el comercio ya puede registrar el fin de la relación (§5.1) y el sistema informa los expedientes sin aviso (§5.2), pero **los plazos no están verificados con asesoría legal**. Responsable: sesión principal de OnboardingGenerico.

### 5.1 El contrato de API

```http
POST /v1/subjects:relationship-ended
Authorization: Bearer <token del comercio>
x-api-key: <clave de API del inquilino, solo AWS>

{
  "subject_ref": "cliente-9f3c2a",
  "ended_at": "2026-08-21T00:00:00Z"
}
```

Requiere la acción `subjects:lifecycle`; un comercio dado de alta antes de que existiera necesita repetir el alta con `--overwrite`. El `subject_ref` va solo en el cuerpo: en la ruta llegaría a los registros de peticiones. El contrato completo está en [`api/openapi.yaml`](../api/openapi.yaml).

Efectos:

1. La fecha se copia como `relationship_ended_at` a cada expediente `DECIDED`, `RETAINED` o `BLOCKED` del titular **creado hasta `ended_at`**, sin cambiar su estado. No hay una tabla de titulares: la fecha desaparece con la purga y no alcanza a una relación posterior.
2. Cada expediente anotado registra un evento de auditoría `RELATIONSHIP_ENDED` con la fecha nueva y la previa, sin `subject_ref`.
3. No se borra nada en el acto: la purga calcula el vencimiento en cada pasada (§5.3).

La respuesta lista las sesiones en `updated`, `unchanged`, `undecided`, `later_relationship` y `unreadable`.

**Sesiones posteriores a la fecha** (decisión del titular del proyecto): las creadas después de `ended_at` son de una relación nueva. No se tocan, sea cual sea su estado, sus expedientes siguen sin vencer y aparecen en `unnotified` cuando corresponda. Un aviso viejo o repetido nunca acorta su plazo.

> ⚠️ **Cuenta la fecha de creación, no la de decisión.** El aviso alcanza a todo expediente creado hasta `ended_at`, aunque se haya decidido después. Si ese expediente es de una relación nueva, el comercio debe informar una fecha anterior a su creación o esperar al fin de esa relación.
>
> En AWS la búsqueda por titular usa un índice eventual: una sesión creada segundos antes del aviso puede no figurar todavía. Queda sin fecha y aparece más adelante en el informe de expedientes sin aviso (§5.2).

| Caso | Resultado |
|---|---|
| Fecha futura o sin zona, campo ausente o inválido | `400` |
| Sesiones creadas después de la fecha | No se tocan; figuran en `later_relationship` |
| Todas las sesiones son posteriores | `200`, con `updated` vacío |
| Misma fecha | `200`, sin escribir (`unchanged`) |
| Fecha posterior a la registrada | Actualiza y audita la previa |
| Fecha anterior a la registrada en un expediente alcanzado | `409`, sin cambiar ningún expediente: acortaría el plazo |
| Titular sin expedientes | `404` |
| Fecha registrada ilegible en un expediente alcanzado | `200`; no se sobrescribe (figura en `unreadable` y requiere corrección) y el aviso sigue con los demás |
| Conflicto de escritura a mitad | `409` `OG_CONCURRENCY`; se repite el aviso completo |

- Las sesiones sin decisión, creadas hasta la fecha, no se marcan (`undecided`): si se deciden después, hay que repetir el aviso.
- Un expediente que la purga ya reservó no se modifica y figura en `unchanged`.
- ⚠️ Un comercio no obligado y sin plazo propio **pierde el expediente en el primer barrido posterior al aviso**.

### 5.2 El caso incómodo: el requirente que nunca notifica

Un requirente puede no llamar nunca a ese endpoint, por olvido o por rotación de sistemas. Sin ese evento, el reloj nunca arranca y los datos se conservan indefinidamente — lo que es un **incumplimiento del principio de limitación del plazo de conservación**, no una postura conservadora segura.

**El sistema solo informa; no borra** (decisión del titular del proyecto). No hay techo que purgue por falta de aviso, de modo que ese riesgo sigue abierto hasta que el responsable notifique.

**Informe de expedientes sin aviso.** Cada pasada de la purga sobre un comercio completo (barrido, baja o simulacro) lista en `unnotified` los expedientes `RETAINED` o `BLOCKED` sin fecha de fin de relación y con más de 365 días desde su creación (`UNNOTIFIED_ALERT_DAYS`). Además, deja en el registro un aviso de nivel advertencia con la cantidad y los identificadores de sesión, sin datos del titular. No son fallos, no cambian el resultado del trabajo y nada se borra por figurar ahí. Si el resultado trae `scan_limit_reached` en verdadero, `unnotified` y `retained` son parciales: la pasada siguiente continúa donde quedó esta (§5.3).

- A pedido, sin borrar nada: en Google, `jobs purge --tenant-id T --dry-run`; en AWS, invocar el trabajo de purga con `{"tenant_id": "T", "dry_run": true}`.
- Sin el barrido periódico encendido (hoy, los tres entornos de Google y `dev` en AWS) el informe solo se obtiene a pedido.

| Control | Estado |
|---|---|
| **Informe de expedientes sin notificación** | Implementado, en el resultado de la purga y en el registro; no se envía al responsable |
| **Cláusula en el DPA** | Contractual: la obligación de notificar el fin de la relación es del responsable y consta por escrito |
| **Alarma operativa** por un comercio que nunca llamó al endpoint | No implementada |

### 5.3 Qué hace hoy la purga con un expediente decidido

> ⚠️ **Los plazos son configuración sin verificar con asesoría legal.** No son un hecho legal; hay que confirmarlos antes de tratar expedientes reales.

| Jurisdicción | Años del país |
|---|---|
| `BO` | 10 |
| `MX` | 10 |
| `PY` | 5 |
| `EU` y sus 27 Estados miembros (`ES`, `DE`, etc.) | 5 (el plazo propio puede llegar hasta 10) |

La regla (`domain/retention.py`) lee tres datos de la configuración del inquilino:

| Dato | Efecto |
|---|---|
| `jurisdiction` | Elige el plazo del país, sin importar mayúsculas ni espacios |
| `retention.kyc_file_retention_days` | Plazo propio del comercio, en días. Rige **el mayor** entre este y el del país: nunca menos que el del país. Una jurisdicción sin plazo en la tabla usa el propio |
| `retention.regulated_entity` | Se presume obligado. Solo el booleano `false`, por instrucción escrita del responsable, exime del plazo **del país**; el plazo propio, si se declaró, sigue rigiendo. Lo fija quien opera el alta, nunca la API del comercio |

El campo `kyc_file_retention_days` de una **especificación de flujo** no lo usa la purga: rigen el del comercio y el del país.

El plazo tiene un solo nombre: `kyc_file_years`, o `min_years` distinto de su valor por defecto (5), invalidan la configuración. El alta rechaza una jurisdicción sin plazo de país ni propio.

El plazo vence en `max(creación de la sesión, fin de la relación) + plazo` (un 29 de febrero sin equivalente pasa al 1 de marzo). **Sin fin de relación registrado no vence nunca**: lo registra el comercio (§5.1) y, si no avisa, la purga solo lo informa (§5.2).

| Situación de un expediente decidido | Pedido sobre la sesión | Baja del inquilino | Barrido |
|---|---|---|---|
| Plazo vencido | Purga completa | Purga completa | Purga completa |
| Comercio no obligado y sin plazo propio | Purga completa | Purga completa | Purga completa solo con fin de relación registrado |
| Plazo vigente o sin fin registrado | Se borra la biometría; queda `BLOCKED` | Se borra la biometría; queda `BLOCKED` | No se toca; se informa |
| Configuración o fecha que no se entiende | Se borra la biometría; queda `BLOCKED`; `failed` | Igual | No se toca; `failed` |

- Un comercio no obligado **con** plazo propio sigue las filas de plazo vencido o vigente, con ese plazo.
- Un expediente `DECIDED` sin sellar se sella y sigue la misma tabla.
- La biometría que se borra es la selfie, el video y la foto de referencia de la prueba de vida. **El retrato impreso en el documento se conserva con el documento.**
- Lo que queda bajo retención se informa en `retained` (`session_id`, `code: OG_RETENTION_ACTIVE`, `purgeable_from`, que es `null` sin fin registrado). No es un fallo: el lote no lo reintenta. **Nadie puede forzar el borrado total.**
- Lo que no se pudo evaluar va a `failed`, con `code: OG_RETENTION_UNEVALUATED` en `failure_reasons`.
- Un expediente `BLOCKED` no admite otra decisión ni nuevos artefactos.
- La baja **exige un comercio suspendido** (`provision.py suspend`): pedirla sobre uno activo, o combinada con `session_id`, se rechaza sin escribir nada ([ADR-0024](adr/0024-destruccion-automatica-de-la-clave-del-comercio.md)).
- La clave no se destruye mientras quede un expediente `DECIDED`, `RETAINED` o `BLOCKED`, y el pedido lo informa con `key_withheld`. El pedido deja una constancia `pending` sin datos personales (ámbito `offboarding` del almacén de idempotencia).
- **El cierre es automático**: el barrido, o el pedido repetido, destruye la clave solo si la constancia es de la suspensión vigente, el comercio sigue suspendido, el pedido tiene al menos 2 horas y no queda nada sin purgar ni expedientes decididos, retenidos o bloqueados. El primer pedido nunca la destruye en el acto. Reactivar el comercio anula el pedido. **No hay ventana de arrepentimiento.**

**Purga a medias.** Antes de borrar, la purga reserva la sesión (`purge_claimed`), en cualquier estado. Si el borrado falla, ese primer fallo corta la pasada; el barrido siguiente la retoma y la completa sin volver a evaluar la retención, porque la reserva solo se gana cuando la purga estaba permitida. Si vuelve a fallar, queda en `failed` y las demás siguen. Un vencido por trabado cuya fecha de vencimiento no se entiende queda en `failed` con `code: OG_STALLED_AT_INVALID`.

**Trámites trabados sin decisión** (decisión del titular del proyecto). Una sesión en `PROCESSING`, `PENDING_REVIEW`, `IN_REVIEW` o `FAILED` sin movimiento durante 30 días (`STALLED_AFTER`), contados desde su último evento de auditoría o desde la creación, pasa a `EXPIRED` en el barrido de vencimiento, que lo audita con `reason: stalled`. La purga la trata como los demás incompletos, pero espera 7 días desde ese vencimiento; un pedido sobre la sesión o la baja del comercio no esperan. No alcanza a los expedientes decididos. Cada corrida lee como máximo 5000 trámites trabados por comercio (`STALLED_SCAN_LIMIT`), repartidos entre los cuatro estados; si un estado llena su parte, el resultado lleva `scan_limit_reached` y el registro un aviso, y la corrida siguiente continúa donde quedó esta, con el mismo cursor que la purga, de modo que una trabada posterior a ese corte vence en una corrida posterior. Cada corrida vence hasta 500 sesiones por comercio y reserva una quinta parte para las trabadas (`STALLED_RESERVE_DIVISOR`), de modo que las vencidas por fecha no las desplacen; lo que las trabadas no usan vuelve a las vencidas. El cupo de trabadas se reparte por partes iguales entre los cuatro estados y una segunda vuelta entrega lo sobrante a los que llenaron su parte. Las altas vencidas se buscan por fecha de vencimiento, con un índice disperso por comercio ([ADR-0025](adr/0025-vencimiento-por-fecha-con-indice-disperso.md)): las vigentes no las tapan. Cada una se relee antes de vencerla, así que una entrada atrasada del índice no vence nada. Se releen como máximo 5000 por comercio y corrida (`OVERDUE_READ_LIMIT`); al llegar a ese tope, el resultado lleva `scan_limit_reached` y el registro un aviso. Un alta vencida con el registro ilegible (uno que no se puede decodificar: esquema desconocido, campos ausentes, nulos o de otro tipo, estado desconocido, fecha mal escrita, números desmedidos, JSON inválido o demasiado anidado, o un ítem sin agregado) se salta, con un aviso que lleva el comercio y un código, y cuenta en `unreadable_count`; después de barrer a todos los comercios, el trabajo termina en error en cada corrida hasta que se corrija o se elimine el registro (decisión del titular del proyecto). Límites conocidos: el tope de 500 sigue: si se abandonan más altas que esas por comercio y corrida, el atraso crece; un registro ilegible de un estado trabado hace fallar el barrido del comercio; cuando las vencidas llenan su parte, con topes de 5 a 19 por corrida la reserva de trabadas es de 1 a 3 y no alcanza a los cuatro estados, y con menos de 4 no hay reparto (producción usa 500); y al cortar por cupo las lecturas de trabadas pueden exceder su tope en menos de una página por recorrido. Al llegar al tope, el resultado lleva `max_sessions_reached`. No se avisa al comercio; el caso de revisión se descarta al intentar asignarlo o al purgar. **Sin el barrido de vencimiento encendido (hoy, los tres entornos de Google) nada de esto ocurre.**

**Pendiente de decidir antes de que algún código use `block()`:** un expediente `BLOCKED` por limitación del tratamiento (sin pedido de borrado) no se toca ante un pedido de borrado, ni siquiera su biometría. Se informa en `skipped_blocked` y la auditoría registra `OG_PROCESSING_RESTRICTED`.

Pendiente y límites conocidos:

- El comercio suspendido tiene que seguir en `OG_TENANT_IDS` para que el barrido complete su baja. En Google, con el barrido apagado, la baja se completa repitiendo el pedido.
- **Producción no vence los documentos por edad.** El ciclo de vida del almacén cuenta desde la carga, no desde el fin de la relación, así que en `prd` los depósitos de documentos ya no tienen esa regla en ninguna de las dos nubes: el plazo lo aplica solo la purga. La biometría no cambia (1095 días), y siguen las reglas de versiones no actuales, cargas incompletas, marcas vacías y transiciones.
- Los ciclos de vida de documentos de `dev` (30 días) y `stg` (180) solo valen **sin datos reales**.
- **La purga lee con tope y rota.** Ningún listado por estado es ilimitado: el barrido lee hasta 2500 sesiones por estado y comercio (`SWEEP_READ_LIMIT`) y purga hasta 500 incompletas por estado (`INCOMPLETE_TAKE_LIMIT`); la baja pedida lee hasta 10 000 (`OFFBOARDING_READ_LIMIT`). Cada pasada sigue donde quedó la anterior y da la vuelta al llegar al final, así que N expedientes de un estado se cubren en unas N/2500 pasadas del barrido. El cursor guarda una fecha y un identificador de sesión, sin datos del titular; el simulacro no lo mueve.
- **La baja repasa lo que aparece durante la pasada.** Repite la vuelta mientras encuentre sesiones nuevas, con el mismo presupuesto de lecturas por estado. Si al terminar queda alguna incompleta o sin decidir, el resultado lleva `scan_limit_reached`.
- Cuando se llega a un tope, el resultado lleva `scan_limit_reached` y el registro un aviso: no es un fallo. `retained`, `skipped_blocked` y `unnotified` son entonces parciales, y la constancia de la baja no estima `purgeable_from`.
- **Repita la baja mientras `scan_limit_reached` sea verdadero y la pasada anterior haya purgado algo.** Si es verdadero sin haber purgado nada, haga un pedido más, porque pudo aparecer una sesión al final de la pasada y el resultado no distingue ese caso del tope; si ese pedido tampoco purga nada y `failed` está vacío, lo leído está retenido por su plazo (`key_withheld`) y el barrido lo purga al vencer. La marca puede salir verdadera sin que falte nada: con tantas sesiones en un estado como el tope o, en la baja, con más de la mitad, porque el repaso gasta el mismo presupuesto.
- Con más de 10 000 expedientes en un estado, complete además tantos pedidos como tramos de 10 000 haya: el borrado de la biometría de un expediente bajo retención ocurre cuando un pedido lo lee, y el barrido no lo hace.
- La clave no se destruye ni se escribe `closing` mientras quede una sesión sin purgar, aunque la pasada no la haya leído.

## 6. Mecanismos de purga

### 6.1 Qué NO se usa como mecanismo de borrado

| Mecanismo | Por qué no |
|---|---|
| **TTL de DynamoDB** | Borrado típico en 48 h tras la expiración, **no garantizado ni transaccional** |
| **TTL de Firestore** | Borrado *"típicamente dentro de 24 h"*, no garantizado; **los documentos expirados siguen apareciendo en consultas** hasta borrarse de verdad. Además, **no borra subcolecciones** |
| **Ciclo de vida de objetos** | Los cambios de configuración tardan **hasta 24 h** en surtir efecto y la ejecución es asíncrona, pudiendo ir muy por detrás del cumplimiento de la condición. Idéntico en ambas nubes |
| **Borrado simple en GCS** | **El soft-delete está activo por defecto y retiene los objetos borrados 7 días.** Un `Delete` no es un borrado. Hay que desactivar la política explícitamente o documentar la ventana. S3 no tiene este comportamiento por defecto |

Los TTL y los ciclos de vida **sí** se usan para la clase `EFIMERO` y para claves de idempotencia, donde la garantía diferida es aceptable.

### 6.2 El proceso de purga

```mermaid
sequenceDiagram
    autonumber
    participant SCH as Programador
    participant PW as purge-worker
    participant MTX as Mutex distribuido
    participant DB as Tabla de dominio
    participant OBJ as Almacén de objetos
    participant KMS as KMS
    participant AUD as Log de auditoría WORM

    SCH->>PW: disparo (diario, por tenant y jurisdicción)
    PW->>MTX: adquirir(purge:{tenant}:{jurisdiccion}, ttl=30min)
    alt Mutex ocupado
        MTX-->>PW: ocupado
        PW-->>SCH: salir sin efecto (idempotente)
    else Mutex adquirido
        MTX-->>PW: adquirido, lease_id
        PW->>DB: consultar candidatos (GSI1: estado RETAINED, purgable_desde <= hoy)
        loop Por cada titular candidato, en lotes
            PW->>MTX: renovar lease (heartbeat)
            PW->>DB: leer inventario del titular (sesiones, artefactos, evidencias)
            PW->>AUD: registrar INICIO_PURGA {subject_ref, inventario_hash}
            PW->>OBJ: borrar objetos de clase BIOMETRICO y EXPEDIENTE_KYC
            OBJ-->>PW: confirmaciones
            PW->>OBJ: verificar ausencia (HEAD) y soft-delete desactivado
            PW->>KMS: destruir DEK envuelta del SubjectKeyBinding
            PW->>DB: guardar la marca PURGED y registrar FIN_PURGA (una sola transacción)
            Note over PW,DB: la marca conserva id, tenant y fechas; sin sujeto, referencia externa ni pasos
        end
        PW->>MTX: liberar(lease_id)
    end
```

### 6.3 Por qué hace falta un mutex distribuido

La purga es un proceso destructivo, de larga duración y con efectos parciales observables. Sin exclusión mutua:

| Riesgo sin mutex | Manifestación |
|---|---|
| **Ejecución concurrente** | Dos disparos solapados borran el mismo titular; el segundo encuentra objetos ausentes y no distingue "ya borrado" de "fallo de borrado" |
| **Contención de cuota** | Varias purgas concurrentes saturan las cuotas de borrado y de KMS, y compiten con el tráfico productivo |
| **Auditoría inconsistente** | Dos eventos `INICIO_PURGA` sin `FIN_PURGA` correspondiente hacen irreconstruible qué pasó |
| **Interacción con un ejercicio de derechos** | Una purga programada solapada con una supresión bajo petición produce estados intermedios difíciles de explicar a una autoridad |

Implementación del mutex:

```python
def adquirir_mutex(repo, clave: str, ttl_s: int) -> Lease | None:
    """Mutex con lease sobre escritura condicional. Portable a ambos almacenes."""
    ahora = clock.now()
    lease_id = uuid7()
    try:
        repo.put_conditional(
            pk=f"MUTEX#{clave}",
            sk="LOCK",
            item={"lease_id": lease_id, "expires_at": ahora + ttl_s, "holder": host_id()},
            condition="attribute_not_exists(sk) OR expires_at < :ahora",
            values={":ahora": ahora},
        )
        return Lease(lease_id, expires_at=ahora + ttl_s)
    except ConditionalCheckFailed:
        return None
```

Propiedades:

- **Lease con vencimiento**, no bloqueo indefinido: si el worker muere, el mutex se libera solo. Es la misma lección que el `lock_expires_at` de los pasos ([07](07-orquestacion.md) §6.3).
- **Heartbeat** que renueva el lease durante lotes largos.
- **Liberación explícita** al terminar, condicionada al `lease_id` para no liberar el lease de otro.
- **Granularidad por tenant y jurisdicción**: dos tenants purgan en paralelo; el mismo tenant, no.

### 6.4 Orden de las operaciones

El orden no es arbitrario:

| Paso | Por qué en ese orden |
|---|---|
| 1. **Reservar la sesión** y registrar `INICIO_PURGA` en el mismo guardado con versión | Una sesión sin decisión pasa a `CANCELLED`; una ya cerrada solo avanza de versión. Si otro escritor ganó (por ejemplo, una decisión), no se borra nada. Si el proceso muere a mitad, la sesión sigue purgable por reintento y por el barrido |
| 2. Borrar objetos | Es la operación más lenta y la más propensa a fallo parcial. Hacerla primero deja la tabla como registro de qué debía borrarse. En AWS, `delete_prefix` recorre los dos depósitos (documentos y biometría), borra **todas las versiones y los marcadores de borrado** de cada objeto, en lotes de hasta 1000, y no sale de `tenants/<t>/`; si queda algún error lanza una excepción en vez de devolver un conteo parcial |
| 3. **Verificar** ausencia | Un borrado no verificado no es un borrado. Se comprueba con `HEAD` y se confirma que el soft-delete está desactivado en el bucket |
| 4. Destruir la DEK del titular | Tras este paso, cualquier objeto residual es irrecuperable. Es la garantía real |
| 4 bis. **Sellar las claves de subida** | Cada clave entregada, usada o no, recibe una marca vacía y pierde las versiones con contenido; nunca se borra otra marca, por si dos purgas coinciden. Así una dirección de subida todavía vigente no puede dejar contenido después de la purga. Si falla, no se guarda la marca de purga y la sesión se informa en `failed` |
| 5. Guardar la **marca de purga** y registrar `FIN_PURGA` en el mismo acto | El expediente se reemplaza, con el guardado normal y bloqueo optimista, por un registro mínimo del alta: identificador, inquilino, estado `PURGED`, fechas, versión y la clasificación del flujo (país, tipo de documento, nivel, especificación). El sujeto pasa a la constante `purged`; no quedan referencia externa, pasos, artefactos, evidencias ni atributos salvo `purged_at`. Al guardarse sin referencia externa, se limpia el índice por referencia. La marca no lleva vencimiento |
| 6. Idempotencia | Una sesión que ya es marca se omite y se informa en `skipped_purged`; si dos purgas coinciden, la que pierde por versión relee, ve `PURGED` y la omite. El registro de que la sesión existió y fue purgada **sobrevive**, sin PII |

Antes del paso 1, un expediente `RETAINED` o `BLOCKED` por pedido de borrado pasa por la regla de retención (§5.3). Si el plazo sigue vigente, el orden es otro y no hay marca de purga:

| Paso | Qué se hace |
|---|---|
| 1 | Guardar `BLOCKED` con `erasure_requested_at`, junto con `PURGE_REQUESTED` y `RETENTION_APPLIED` |
| 2 | Borrar por ranura (`delete_session_slot`) `SELFIE`, `LIVENESS_VIDEO` y `LIVENESS_REFERENCE`, con sus variantes `-*` y todas sus versiones |
| 3 | Sellar las claves de subida de `SELFIE` y `LIVENESS_VIDEO`. **Nunca las del documento: sellar borra su contenido** |
| 4 | Guardar el expediente sin artefactos biométricos ni atadura de prueba de vida, con `biometrics_erased_at`, junto con `SESSION_STATE_CHANGED` (`reason: biometrics_erased`) |

Un corte se retoma repitiendo el pedido o con el barrido. El documento, los datos cifrados, las evidencias y los casos de revisión no se tocan.

La operación `delete_session_data` ya no existe en el puerto: purgar es guardar la marca, no borrar la fila. `INICIO_PURGA` (`PURGE_REQUESTED`) se registra, en el guardado que reserva la sesión, antes de borrar los objetos y `FIN_PURGA` (`PURGE_COMPLETED`) va junto con la marca, de modo que sin la constancia la marca no se guarda y la purga se puede repetir.

### 6.5 Crypto-shredding y sus plazos

Detalle completo en [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) §8. Lo esencial para este documento:

| Nivel | Mecanismo | Plazo efectivo |
|---|---|---|
| **DEK del titular** (envuelta, en la tabla) | Borrado directo del registro | **Inmediato** |
| **Branch key del tenant** | Programación de destrucción en el KMS | **AWS: 7–30 días** (mínimo 7). **GCP: 30 días por defecto**, configurable |
| **CMK raíz de jurisdicción** | Idem | Recurso de último extremo, con doble autorización |

**Plazo comprometido con el cliente: 35 días naturales** desde la solicitud efectiva, lo que acomoda la configuración por defecto de GCP con margen. El borrado del almacén primario es **inmediato**; los 35 días cubren las trazas residuales y la destrucción del material de segundo nivel cuando aplica.

La ventana de destrucción de Cloud KMS se puede configurar entre **24 horas** y **120 días**, y queda fija desde la creación de la clave ([documentación de Cloud KMS](https://docs.cloud.google.com/kms/docs/key-states), consultada el 01/01/2027; D-08, cerrada). El mínimo de 24 h no rige para claves de solo importación, que admiten 0; este producto no usa claves importadas. El plazo comprometido de 35 días no cambia.

En AWS ([ADR-0019](adr/0019-cifrado-de-campos-propio-en-aws.md)) la clave del inquilino se borra de `og-{env}-keystore` de inmediato y queda una lápida que impide recrearla; las instancias con la clave en caché dejan de usarla en 300 s como máximo. La tabla `keystore` no tiene recuperación a un punto en el tiempo, por lo que **destruir la clave de un inquilino es definitivo**. Con CMK dedicada se programa además su borrado en KMS a 30 días.

### 6.6 Qué el crypto-shredding no alcanza

| Elemento | Tratamiento |
|---|---|
| Copias de seguridad del propio KMS del proveedor | Se rige por las políticas del proveedor; el compromiso contractual se limita a lo documentado |
| Datos en poder de subencargados | Su borrado se rige por su propio DPA. Por eso el registro de subencargados incluye su SLA de borrado, y la purga dispara la solicitud correspondiente |
| Logs operativos | **No contienen PII por construcción** ([13](13-observabilidad-y-sre.md) §2), salvo la IP de origen del registro de acceso de la API (§2). Un log con PII sería un dato que el crypto-shredding no alcanza |
| Métricas agregadas | Sin PII |
| El hecho de que la sesión existió | Se conserva deliberadamente en la auditoría, sin PII, para poder demostrar la purga |

## 7. Quién decide la política

> **Regla de oro: la política de retención debe fijarla el responsable (cliente B2B) por escrito en el DPA, y el middleware debe implementarla, no elegirla.** Como encargado, seleccionar unilateralmente el plazo de conservación es decidir sobre medios esenciales del tratamiento, con el riesgo de reclasificación a corresponsable del art. 26 del GDPR.

### 7.1 Reparto explícito

| Decisión | Quién |
|---|---|
| Plazo de retención del expediente | **Responsable**, dentro del rango legal de la jurisdicción |
| Si se conserva la plantilla biométrica y por cuánto | **Responsable**, con instrucción expresa; el valor por defecto es no conservarla |
| Si se conserva el vídeo completo de la sesión de liveness | **Responsable** |
| Cuándo termina la relación comercial | **Responsable** (evento de API) |
| Aceptar o rechazar una solicitud de supresión | **Responsable**; el middleware ejecuta |
| Qué se considera expediente KYC frente a biométrico | **Middleware** (es clasificación técnica, y la propone el diseño) |
| Cómo se implementa el borrado | **Middleware** |
| El plazo técnico mínimo alcanzable | **Middleware** (viene impuesto por el KMS) |
| Qué hacer con un expediente sin aviso de fin de relación | **Responsable**; el middleware solo lo informa (§5.2) |

### 7.2 Validación de la política del responsable

El middleware **no acepta cualquier política**. El validador rechaza:

| Configuración rechazada | Motivo |
|---|---|
| Plazo de expediente **inferior** al mínimo de la jurisdicción | Incumplimiento AML: el middleware sería instrumento del incumplimiento |
| Plazo de expediente **superior** al máximo legal, cuando exista | Incumplimiento del principio de limitación del plazo |
| Retención biométrica indefinida | Incompatible con el art. 5.1(e) del GDPR y con el art. 9 |
| Retención biométrica en jurisdicción sin base habilitante clara | Requiere instrucción expresa y motivada del responsable, registrada |
| Retención de auditoría **inferior** a la del expediente | Impediría demostrar que la purga fue conforme |

La política no exige un techo ante la falta de aviso: el sistema no borra por ese motivo (§5.2).

Un rechazo de política es un error de aprovisionamiento del tenant, visible en el momento de configurar y no meses después.

## 8. Ejercicio de derechos

### 8.1 Flujo de una solicitud de supresión

```mermaid
flowchart TD
    A["El responsable recibe la solicitud del titular"] --> B["POST /v1/subjects/{ref}/erasure-request"]
    B --> C["El middleware inventaría los datos del titular por clase"]
    C --> D{"¿Hay obligación AML vigente?"}
    D -->|No| E["Purga completa"]
    D -->|Sí| F["Purga selectiva de clase BIOMETRICO"]
    F --> G["Transición del expediente a BLOCKED"]
    G --> H["Fijar purgable_desde según la política"]
    E --> I["Certificado de actuación al responsable"]
    H --> I
    I --> J["El responsable responde al titular<br/>(30 días hábiles en Paraguay; 1 mes en GDPR)"]
```

El certificado de actuación detalla, por clase de dato: qué se borró, qué se conservó, con qué base legal y hasta cuándo. Es el documento que el responsable adjunta a su respuesta al titular.

### 8.2 Otros derechos

| Derecho | Endpoint | Nota |
|---|---|---|
| Acceso | `GET /v1/subjects/{ref}/export` | Expediente en formato legible, incluyendo evidencias y umbrales aplicados |
| Rectificación | `PATCH /v1/subjects/{ref}/fields` | Genera una **evidencia nueva** que supersede, nunca modifica la anterior (invariante I3) |
| Portabilidad | `GET /v1/subjects/{ref}/export?format=portable` | Formato estructurado y de uso común |
| Limitación del tratamiento | `POST /v1/subjects/{ref}/restrict` | Transición a `BLOCKED` |
| Oposición | Se gestiona en el responsable | El middleware no tiene relación con el titular |

**El middleware nunca atiende directamente a un titular.** Todos los derechos se ejercen ante el responsable, que usa la API. Es coherente con el reparto del art. 28 y evita que el encargado establezca una relación con el interesado que no le corresponde.

## 9. Verificación de la purga

Una purga no verificada no es una purga. Controles:

| Control | Frecuencia | Qué comprueba |
|---|---|---|
| **Reconciliación de inventario** | Por purga | Que cada elemento del inventario registrado en `INICIO_PURGA` tiene confirmación en `FIN_PURGA` |
| **Verificación de ausencia de objetos** | Por purga | `HEAD` sobre cada objeto borrado devuelve ausencia, con soft-delete desactivado |
| **Prueba de indescifrabilidad** | Muestreo semanal | Se intenta descifrar un blob residual de un titular purgado; debe fallar |
| **Auditoría de candidatos vencidos** | Diaria | Ningún titular con `purgable_desde` en el pasado permanece sin purgar más de 48 h |
| **Prueba de aislamiento de la purga** | En CI (prueba A-16) | Purgar el tenant A no afecta a la capacidad de descifrar datos del tenant B |
| **Simulacro de purga completa de tenant** | Semestral, en preproducción | Que el procedimiento de terminación de servicio funciona extremo a extremo |
| **Verificación de destrucción de clave** | Al vencer la ventana | Que el estado de la clave es efectivamente destruida |

El resultado de estos controles alimenta el **certificado de borrado** que se entrega al responsable al terminar el servicio, exigido por el art. 28.3(g) del GDPR.

---

## Referencias

- [`docs/referencias/cumplimiento-normativo-y-estandares.md`](referencias/cumplimiento-normativo-y-estandares.md) — sección C completa: plazos de conservación por jurisdicción con su verificación, el art. 17.3(b) del GDPR y su equivalente paraguayo, los tres límites de la excepción, la separación entre expediente KYC y datos biométricos, la técnica de bloqueo, el cómputo desde el fin de la relación, la matriz operativa de retención, y la regla de que la política la fija el responsable.
- [`docs/referencias/gcp-paridad-de-servicios.md`](referencias/gcp-paridad-de-servicios.md) — TTL de Firestore (borrado diferido, sin garantía, sin borrado de subcolecciones), ciclo de vida de objetos (retraso de hasta 24 h), **soft-delete activo por defecto en GCS con 7 días**, crypto-shredding en Cloud KMS (30 días por defecto; el mínimo, que esta investigación no verificó, se confirmó después, ver §6), Bucket Lock como equivalente WORM.
- [`docs/referencias/aws-arquitecturas-de-referencia.md`](referencias/aws-arquitecturas-de-referencia.md) — TTL de DynamoDB, bloqueo optimista y el fallo del indicador de bloqueo huérfano, incompatibilidad de un TTL corto con los plazos KYC.
- [03 — Modelo de dominio](03-modelo-de-dominio.md) · [06 — Criptografía](06-criptografia-y-gestion-de-claves.md) · [08 — IA y extracción semántica](08-ia-y-extraccion-semantica.md) · [11 — Cumplimiento normativo](11-cumplimiento-normativo.md) · [13 — Observabilidad](13-observabilidad-y-sre.md)
