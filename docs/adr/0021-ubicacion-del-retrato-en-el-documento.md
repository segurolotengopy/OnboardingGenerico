# ADR-0021 — Ubicación del retrato en el documento: filtro por geometría del OCR y revisión humana

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2026-12-23 |
| Decisores | Titular del producto y arquitectura de plataforma |
| Documentos relacionados | [09 — Biometría y liveness](../09-biometria-y-liveness.md) · [ADR-0010](0010-revision-humana-construida-a-medida.md) |

## Contexto

La comparación facial enfrenta la foto verificada de la prueba de vida con los rostros que el servicio halla en la imagen del anverso. Si el retrato del documento está tapado o no se detecta, y en la imagen aparece el rostro de quien hace la prueba, el servicio ve un solo rostro, el propio, y da coincidencia: alguien podría darse de alta con el documento de otra persona. La verificación de falsificación (`FORGERY_DETECTION`) no se ejecuta en ningún caso de uso, así que nada más cubre este hueco.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| Ningún alta debe aprobarse sola con un rostro ajeno al documento | Hace falta comprobar dónde está cada rostro |
| El mismo control en todas las nubes | La regla va en el núcleo, no en un adaptador |
| Sin datos personales en el estado ni en los registros | Solo pueden viajar coordenadas, sin texto, y no se registran |
| Sin fotos reales para calibrar | Los parámetros son provisionales |

## Opciones consideradas

### Opción A — Región a partir de los campos reconocidos por el OCR

**A favor**
- Usa la geometría que ya entregan Textract y Document AI; imprimir texto cualquiera no agranda la región.

**En contra**
- No detecta una foto pegada sobre el retrato. Sin geometría o sin campos reconocidos, todo va a revisión.

### Opción B — Detectar y enderezar el documento con OpenCV

**A favor**
- No depende del OCR.

**En contra**
- Otro cuadrilátero en la imagen lo engaña y contradice la decisión de no enderezar.

### Opción C — Preguntar a un modelo de lenguaje multimodal

**A favor**
- Sin parámetros geométricos.

**En contra**
- Es manipulable con el contenido de la propia imagen.

## Decisión

Se adopta la opción A como **filtro**, con revisión humana.

- La región es la envolvente de los bloques donde aparecen el número de documento, los nombres, los apellidos y las fechas de nacimiento y de caducidad. Todo campo leído debe aparecer en exactamente un bloque y hacen falta al menos tres; si no, no hay región. Un bloque solo cuenta si su caja tiene forma de línea de texto (alto de hasta el 10 % y superficie de hasta el 8 % de la imagen) y no contiene a otro de los anclados, y la envolvente no puede superar el 50 % de la imagen (topes **por calibrar**). Se guarda con el anverso aceptado, como cuatro enteros en diezmilésimas.
- Todos los rostros deben caer, al menos en un 95 % de su superficie, en la región ampliada en 0,6 veces su tamaño por cada lado, y el mayor debe ocupar entre el 1 % y el 25 % de esa región ampliada. Son constantes de plataforma **por calibrar con fotos reales**: ningún inquilino puede aflojarlas.
- La regla la aplica el caso de uso, igual para todas las nubes.
- Una coincidencia parcial, un documento sin rostro y una coincidencia sin ubicación confirmada quedan como inconclusas y las decide una persona. La razón dice por qué: `FACE_PORTRAIT_OUTSIDE` (algún rostro fuera de la zona), `FACE_PORTRAIT_NOT_FOUND` (el documento no muestra rostro), `FACE_PORTRAIT_NO_GEOMETRY` (sin región o sin cajas), `FACE_PORTRAIT_IMPLAUSIBLE_SIZE`, `FACE_PARTIAL_MATCH` (algún rostro del documento no coincide; se suma a la anterior si además el control no dio dentro) y `FACE_PORTRAIT_UNCONFIRMED` (dentro de la zona, pendiente de confirmación). La evidencia guarda el resultado del control como un código numérico, sin coordenadas.
- `OG_DOCUMENT_FACE_AUTO_MATCH` nace apagado (decisión del titular del 23/12/2026, opción «filtro y revisión humana»): con él apagado **toda** coincidencia va a revisión humana. Encenderlo aprueba sin persona solo un cotejo superado, sin coincidencia parcial y con el control exactamente dentro de la zona; una evidencia sin ese resultado, o con uno desconocido, va a revisión. Aprueba las que superan el filtro y acepta los ataques que se listan abajo. El interruptor se consulta al comparar y otra vez al decidir: apagarlo envía a revisión también las altas abiertas que ya habían superado el cotejo.

Este control **no** acredita que el documento sea auténtico.

### Condiciones para encender el interruptor

`OG_DOCUMENT_FACE_AUTO_MATCH` no se enciende mientras no se cumplan las tres:

1. Hay una verificación de falsificación activa en el flujo.
2. La orientación de la imagen está normalizada, o verificada como igual en el OCR (Textract) y en el comparador (Rekognition). Una caja girada o reflejada puede pasar de fuera a dentro, y quien sube la imagen controla su EXIF.
3. Los márgenes y los topes están calibrados con fotos reales.

## Consecuencias

### Positivas

- La cara a tamaño natural junto al documento, con el retrato tapado, deja de aprobarse cuando la región sale solo del texto del propio documento. No es así si hay texto impreso junto a esa cara (ver abajo).

### Negativas

- Una foto propia pegada sobre el retrato pasa el filtro, y también una cara pequeña o lejana junto al borde de la región.
- Con el interruptor encendido también aprueban: el número de documento impreso con espacios en el documento y escrito junto a la cara sin ellos; un nombre partido en dos líneas en el documento y escrito entero junto a la cara; y todos los campos impresos junto a la cara cuando los del documento no se leen o no se reconocen.
- Un anverso que trae los nombres también en la zona de lectura mecánica (MRZ) no ancla los nombres, porque aparecen en más de un bloque: esas altas van **siempre** a revisión.
- Texto impreso junto a una cara externa puede desplazar la región: si el documento trae un dato en un formato que no se reconoce (una fecha con el mes en letras) o no lo trae legible (la caducidad), el mismo dato impreso junto a la cara ancla el campo, y el filtro la da por buena mientras la envolvente siga bajo los topes.
- Más revisiones legítimas: fechas con el mes en letras, nombres repartidos en varias líneas.
- En los flujos que no extraen los datos al aceptar el anverso (sin extracción, o con una extracción que espera al dorso) no hay región: el cotejo siempre va a revisión humana.
- Con un proveedor que no informa los rostros (Google hoy) el cotejo siempre va a revisión humana.

### Neutras

- Las sesiones anteriores a este cambio no tienen región y van a revisión; no hay migración.

## Criterios de revisión

- Se dispone de fotos reales por tipo de documento para calibrar márgenes y proporciones, y para medir la tasa de revisión.
- Se comprueba que el OCR y el comparador usan la misma orientación EXIF (requisito para encender el interruptor).
- Se incorpora una verificación de falsificación activa en el flujo.

## Referencias

- [09 — Biometría y liveness, §2.1](../09-biometria-y-liveness.md)
