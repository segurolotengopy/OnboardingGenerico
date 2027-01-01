# ADR-0026 — Sin búsqueda por datos cifrados; la huella se conserva en 128 bits

| Campo | Valor |
|---|---|
| Estado | Aceptada |
| Fecha | 2027-01-01 |
| Decisores | Titular del producto (decisión del 01/01/2027) y arquitectura de plataforma |
| Documentos relacionados | [ADR-0019](0019-cifrado-de-campos-propio-en-aws.md) · [ADR-0022](0022-cifrado-de-campos-propio-en-google.md) · [03 — Modelo de dominio](../03-modelo-de-dominio.md) §4.5 · [06 — Criptografía](../06-criptografia-y-gestion-de-claves.md) §6 |

## Contexto

[06 — Criptografía](../06-criptografia-y-gestion-de-claves.md) §6.3 fijaba huellas de búsqueda (*beacons*) truncadas a 16 o 19 bits según el campo y remitía a un ADR que nunca se escribió. Ese diseño suponía el AWS Database Encryption SDK, que ninguna de las dos nubes usa (ADR-0019 y ADR-0022). El código actual es distinto:

- `EnvelopeFieldCipher.beacon` (`crypto/envelope.py`) y `AesGcmFieldCipher.beacon` (`adapters/aead.py`) calculan un HMAC-SHA256 con una clave derivada por comercio y conservan 32 caracteres hexadecimales, es decir, **128 bits**. El resultado es `<tenant_id>#<huella>`.
- El valor entra al HMAC tal como llega: no se normaliza.
- Ningún código de `src/` llama a `beacon()`.
- El índice `GSI3-beacon` está declarado en Terraform, pero ningún adaptador escribe su atributo.

## Fuerzas en tensión

| Fuerza | Implicación |
|---|---|
| La longitud de una huella no se puede cambiar sin recalcular lo ya escrito | Conviene fijarla recién cuando se sepa qué campo se busca y con qué población |
| Una huella determinista revela qué registros comparten un valor | A 128 bits la huella revela toda igualdad y frecuencia de valores dentro del comercio (no entre comercios: la clave es por comercio); cada campo buscado necesita su propio análisis de fuga |
| Truncar la huella limita esa fuga y produce falsos positivos | La longitud equilibra ambas cosas y la consulta tiene que descartar los falsos positivos después de descifrar |
| El criterio de salida de F0 pide las longitudes registradas en un ADR | Hay que dejar escrito el estado real, no uno que el código no cumple |

## Opciones consideradas

### Opción A — Truncar ahora a 16 o 19 bits por campo

**A favor**
- Coincide con el diseño de referencia de `06` §6.3.

**En contra**
- Fija longitudes para búsquedas que no existen, con poblaciones estimadas.
- Exige cambiar código que hoy nadie usa.

### Opción B — Registrar que hoy no se busca y conservar la huella completa

**A favor**
- Describe lo que el código hace y no compromete una longitud antes de tiempo.
- No cambia código ni datos.

**En contra**
- El producto no ofrece búsqueda por un dato cifrado.

## Decisión

Se adopta la opción B.

1. **Hoy el producto no busca por datos cifrados.**
2. El cálculo de 128 bits se conserva tal como está en el código, pero **esa huella no debe escribirse en un índice tal cual**: a esa longitud revela toda igualdad y frecuencia de valores dentro del comercio. Una prueba fija su longitud en los dos cifradores.
3. Antes del primer uso de búsqueda por un campo cifrado se exige **un ADR por campo** que fije su longitud truncada, con su análisis de fuga de información y de falsos positivos, la normalización del valor y la prueba que verifica la longitud desplegada. Truncar no solo introduce falsos positivos: es lo que limita la fuga. Rige además la exclusión de campos de [06](../06-criptografia-y-gestion-de-claves.md) §6.5.

## Consecuencias

### Positivas

- No hay ninguna longitud irreversible comprometida: no existen huellas guardadas.
- El criterio de salida de F0 sobre las longitudes queda cumplido con este ADR y su prueba.

### Negativas

- No se puede buscar un registro por correo, número de documento, teléfono u otro dato cifrado.
- Habilitar la búsqueda después exige calcular la huella de los registros ya escritos, lo que obliga a descifrarlos y reescribirlos.

### Neutras

- El índice `GSI3-beacon` sigue declarado y sin uso.
- Se revierte con un ADR nuevo.

## Criterios de revisión

- Un caso de uso necesita consultar por un campo cifrado.

## Referencias

- [06 — Criptografía y gestión de claves](../06-criptografia-y-gestion-de-claves.md) §6
- [19 — Roadmap](../19-roadmap.md), fase F0 y riesgo R-09
