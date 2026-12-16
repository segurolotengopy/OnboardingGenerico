# ADR-0017 — Rekognition Face Liveness como excepción temporal al ADR-0009, solo en AWS

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-16 |
| Decisores | Titular del proyecto (decisión del 2026-12-16, por botón), con Arquitectura de plataforma |
| Documentos relacionados | [ADR-0009](0009-liveness-mediante-proveedor-certificado-unico.md) · [ADR-0011](0011-punteros-a-objetos-en-lugar-de-payloads.md) · [09 — Biometría y liveness](../09-biometria-y-liveness.md) · [11 — Cumplimiento normativo](../11-cumplimiento-normativo.md) · [12 — Retención y borrado](../12-retencion-y-borrado.md) |

## Contexto

El [ADR-0009](0009-liveness-mediante-proveedor-certificado-unico.md) fija un único proveedor SaaS con certificación iBeta PAD para ambas nubes y exige, como requisito contractual separado, detección de ataques de inyección. Ese proveedor aún no está contratado ni integrado: el cliente `SaasLivenessClient` existe, pero no hay contrato ni credenciales. Mientras tanto, el código ya tenía un adaptador de Amazon Rekognition Face Liveness (`RekognitionLiveness`) con tres defectos que esta decisión corrige: pedía a Rekognition dejar las imágenes en el bucket de artefactos sin indicar la clave de la plataforma, lanzaba `NotImplementedError` si había imagen, y comparaba la selfie consigo misma cuando no había foto de referencia.

El titular decidió el 2026-12-16 dejar Rekognition **provisional en AWS**, como excepción temporal y escrita al ADR-0009, en vez de retirarlo o de esperar al SaaS.

Hechos que se tienen presentes (el repo los recoge en [09](../09-biometria-y-liveness.md) §4 y en [cumplimiento-normativo-y-estandares §B.7.4](../referencias/cumplimiento-normativo-y-estandares.md)):

- La CNBV exige para el onboarding no presencial una prueba de vida certificada capaz de detectar *deepfakes*, máscaras, fotos estáticas y ataques de inyección ([11 — Cumplimiento normativo](../11-cumplimiento-normativo.md), apartado «CNBV — reforma biométrica del 1 de julio de 2026»). El repo marca esos datos como pendientes de verificación en el texto del DOF.
- ISO/IEC 30107-3 cubre ataques de presentación, no de inyección ([09](../09-biometria-y-liveness.md) §4.3 y §5).
- AWS **no informa de inyección por sesión**: la respuesta de [`GetFaceLivenessSessionResults`](https://docs.aws.amazon.com/rekognition/latest/APIReference/API_GetFaceLivenessSessionResults.html) trae `AuditImages`, `Challenge`, `Confidence`, `Feedback`, `Metadata`, `ReferenceImage`, `SessionId` y `Status`, y ninguno lo indica (consultado el 2026-12-16).
- AWS declara en su [FAQ](https://docs.aws.amazon.com/rekognition/latest/dg/face-liveness-faq.html) los niveles 1 y 2 de iBeta PAD. La [carta de iBeta del 19/10/2023](https://www.ibeta.com/wp-content/uploads/2023/10/231019-Amazon-Rekognition-PAD-Level-2-Confirmation-Letter.pdf) es de Nivel 2 y cubre la aplicación Amazon Rekognition Face Liveness v1.0 con el componente de servidor 3.4.15.0, en un Samsung Galaxy S21 con Android 12: ningún ataque aceptado en 750 intentos, con un umbral de 50 %. No cubre otros dispositivos, navegadores ni versiones (consultadas el 2026-12-16).
- Face Liveness solo está disponible en algunas regiones de AWS, entre ellas São Paulo y Norte de Virginia; la lista vigente está en la misma FAQ.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| El ADR-0009 exige proveedor certificado único y detección de inyección | Rekognition no cumple lo segundo y no es el proveedor único: es una excepción, no un cambio de criterio |
| El primer cliente puede desplegar en AWS y aún no hay proveedor contratado | Un adaptador correcto en AWS permite avanzar con la integración de frontend |
| La foto de referencia es un dato biométrico | Debe guardarse cifrada, en la carpeta del inquilino y de la sesión, con fecha de purga |
| Nada de imágenes ni respuestas completas en el estado del orquestador | La foto viaja como `ObjectRef` ([ADR-0011](0011-punteros-a-objetos-en-lugar-de-payloads.md)) |
| No atribuir al proveedor más de lo que publica | El nivel PAD se registra como «declarado por AWS» con fecha, y la inyección como «no evaluada» |

## Opciones consideradas

### Opción A — Retirar Rekognition y esperar al SaaS certificado

**A favor**
- Cumple el ADR-0009 sin excepciones.
- Ningún riesgo de que alguien lo use en un caso regulado.

**En contra**
- No hay proveedor SaaS contratado: el flujo de selfie no puede probarse de punta a punta en ninguna nube.
- Retrasa la integración de frontend, que debe construirse contra un SDK de captura.

### Opción B — Rekognition provisional en AWS, con la foto de referencia recibida como bytes y guardada en el almacén propio

Se crea la sesión con la clave KMS de la plataforma, sin imágenes de auditoría y con reto de movimiento y luces. Se guarda solo la foto de referencia que AWS verificó.

**A favor**
- La foto queda en nuestro almacén con el mismo cifrado, prefijo de inquilino y fecha de purga que la selfie, y la purga la borra.
- No hay bucket intermedio ni `OutputConfig` que gestionar.
- Se puede calcular el `sha256` sin descargar de otro bucket (resuelve el `NotImplementedError` anterior).

**En contra**
- Los bytes de la imagen pasan por la memoria de la función (acotados por `max_artifact_bytes`).
- Es un adaptador sin equivalente en GCP.

### Opción C — Rekognition con `OutputConfig` (imágenes de auditoría en un bucket)

**A favor**
- Los bytes no pasan por la función.

**En contra**
- Obliga a descargar para calcular el digest (invariante I6) y a gobernar un segundo destino de datos biométricos.
- Deja imágenes de auditoría que el plan de purga no cubre de forma natural.

## Decisión

**Se adopta la opción B como excepción temporal al ADR-0009, solo en AWS.** El ADR-0009 sigue vigente: el proveedor SaaS certificado sigue siendo el destino.

Reglas de la excepción:

1. **Alcance.** Solo el despliegue en AWS. No se usa en GCP.
2. **Qué cuenta como superada la prueba de vida.** El estado es `SUCCEEDED`, la confianza es 0,90 o más (`OG_LIVENESS_MIN_SCORE`), el reto realizado es `FaceMovementAndLightChallenge` (movimiento con luces) y llegó la foto de referencia. En cualquier otro caso no pasa y no se guarda nada.
3. **Cifrado.** La clave de la plataforma, por ARN, tanto en Rekognition (`KmsKeyId`) como en S3 (`SSEKMSKeyId`), porque la política del bucket compara el ARN.
4. **Cotejo facial.** Solo contra la foto de referencia verificada. Sin ella no hay comparación y el resultado es negativo; la selfie nunca se compara consigo misma.
5. **Fecha tope.** La excepción se revisa a más tardar el **16/06/2027**. Llegada la fecha se renueva con una decisión nueva (un ADR que supere a este) o se reemplaza por el proveedor del ADR-0009. Nada se apaga solo: no hay temporizador ni bloqueo en el código.
6. **México (CNBV).** Los clientes regulados por la CNBV de México quedan **fuera** de la excepción: no salen a producción con Rekognition y necesitan un proveedor certificado que acredite la detección de inyección (ver Contexto). **Hoy no hay ningún control técnico que lo impida**; es una regla escrita en este ADR y depende de quien configure cada despliegue y cada cliente.

### Lo que esta decisión NO afirma

- No afirma que Rekognition detecte ataques de inyección: AWS no lo informa por sesión. El sistema registra «inyección no evaluada» (`injection_reported = false`); `injection_detected = false` en ese caso no significa «no hubo inyección».
- No afirma una certificación propia ni del middleware. El nivel PAD se registra como `aws-declared:iBeta-PAD-L2@2023-10-19`: es lo que AWS declara, con la fecha de la carta, y esa carta es de Nivel 2 para la aplicación y el dispositivo que se citan en el Contexto.
- No afirma métricas propias (APCER, BPCER, IAPAR) de esta integración: no se midieron.
- No cubre `FaceMatchPort`, que sigue sus propias reglas.

## Consecuencias

### Positivas

- La prueba de vida en AWS queda con una foto verificada y trazable. El flujo completo todavía no corre en AWS: falta implementar la lectura de sesiones en DynamoDB, un pendiente anterior a esta decisión.
- La foto de referencia queda cifrada con la clave de la plataforma, bajo el prefijo del inquilino y de la sesión, con la misma fecha de purga que la selfie.
- Desaparece la comparación de la selfie consigo misma; sin foto verificada, la decisión no aprueba por omisión.
- IAM de las funciones concede solo `rekognition:CreateFaceLivenessSession` y `rekognition:GetFaceLivenessSessionResults`.

### Negativas

- Incumple de forma temporal el requisito de detección de inyección del ADR-0009.
- Un adaptador solo de AWS: la asimetría con GCP que el ADR-0009 quería evitar existe mientras dure la excepción.
- No hay control técnico que impida usarlo con clientes de la CNBV.
- En GCP, los flujos con comparación facial se rechazan hasta que el proveedor del ADR-0009 entregue una foto de referencia. Antes aprobaban comparando la selfie consigo misma.
- Si la sesión de AWS vence o la foto de referencia no llega, la persona queda rechazada y no puede repetir dentro del mismo onboarding, aunque AWS recomienda reintentar. Lo primero ya ocurría; lo segundo es nuevo, porque antes se aprobaba comparando la selfie consigo misma.
- **Corregido:** la repetición ya es posible cuando la prueba no llegó a evaluarse (creada, en curso o vencida) o AWS la dio por superada sin entregar la foto. Sigue sin serlo tras un puntaje bajo, un reto distinto, un `FAILED` o una inyección detectada; cerrado el paso no se crea otra prueba ni se reemplaza la foto.
- La foto de referencia es un dato biométrico más que purgar y que declarar en la DPIA; el borrado por prefijo en S3 aún no está implementado (defecto previo, fuera de este cambio).
- El cliente que integre el SDK de captura de Rekognition tendrá que rehacer esa integración al pasar al SaaS.

### Neutras

- La puntuación `injection_reported` (1,0 o 0,0) se añade a la evidencia de liveness; el motor de decisión la ignora.
- `ArtifactSlot.LIVENESS_REFERENCE` es una ranura que escribe solo el servidor: el cliente no puede subirla ni declararla en una especificación de flujo.
- La variable `OG_STORAGE_KMS_KEY_ARN` pasa a ser obligatoria para escribir en S3.

## Criterios de revisión

- **16/06/2027:** revisión obligatoria (renovar con una decisión nueva o reemplazar).
- **Antes de esa fecha**, si se contrata e integra el proveedor del ADR-0009 en AWS: retirar el adaptador y marcar este ADR como `Superada`.
- Si AWS publica detección de inyección por sesión o una certificación que la cubra, reevaluar el registro de «inyección no evaluada».
- Si un cliente regulado por la CNBV pide salir a producción, no usar esta excepción: aplicar el ADR-0009.
- Si el titular decide añadir un control técnico para la regla de México, escribir su propio ADR o PR.

## Referencias

- [ADR-0009](0009-liveness-mediante-proveedor-certificado-unico.md)
- [09 — Biometría y liveness](../09-biometria-y-liveness.md) §4 y §5
- [11 — Cumplimiento normativo, CNBV](../11-cumplimiento-normativo.md)
- [cumplimiento-normativo-y-estandares §B.7.4](../referencias/cumplimiento-normativo-y-estandares.md)
- [iBeta — ISO 30107-3 PAD Test Methodology and Confirmation Letters](https://www.ibeta.com/iso-30107-3-presentation-attack-detection-confirmation-letters/)
- [AWS — FAQ de Face Liveness](https://docs.aws.amazon.com/rekognition/latest/dg/face-liveness-faq.html)
- [iBeta — carta de Nivel 2 de Amazon Rekognition Face Liveness, 19/10/2023](https://www.ibeta.com/wp-content/uploads/2023/10/231019-Amazon-Rekognition-PAD-Level-2-Confirmation-Letter.pdf)
