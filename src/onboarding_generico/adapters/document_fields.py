"""Reglas comunes a las dos nubes sobre las imágenes y los campos del documento.

Sin SDK de nube: cruce de la confianza de cada campo con el texto del OCR, tipo de imagen por su
contenido y sesión a la que pertenece una referencia.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ..domain.value_objects import ObjectRef

#: Campos que el modelo deduce del diseño del documento en vez de transcribirlos: no se
#: pueden cruzar contra el texto del OCR.
_INFERRED_FIELDS = frozenset({"document_type"})

#: Etiquetas impresas que acompañan a los campos de catálogo corto. Sin etiqueta conocida,
#: un valor de catálogo o de un solo carácter no se da nunca por confirmado.
_SHORT_FIELD_LABELS = {"sex": frozenset({"sexo", "sex", "genero"})}

#: Valores de sexo que un documento o un formulario pueden traer impresos.
_SEX_WORDS = frozenset(
    {"m", "f", "x", "masculino", "femenino", "hombre", "mujer", "male", "female"}
)

#: Forma de fecha: un token así no confirma un número de documento.
_DATE_SHAPE = re.compile(r"\d{1,2}[./-]\d{1,2}[./-](\d{2}|\d{4})|\d{4}[./-]\d{1,2}[./-]\d{1,2}")

#: Campos que deben coincidir tal cual con un token impreso: ni se unen ni se les quitan
#: separadores.
_SINGLE_TOKEN_FIELDS = frozenset({"id_number"})


def field_confidence(
    data: Mapping[str, Any], schema: Mapping[str, Any], ocr_text: str
) -> dict[str, float]:
    """Confianza por campo, cruzando lo que leyó el modelo con el texto del OCR.

    El modelo no emite una confianza calibrada por campo, así que no se le pide: un valor
    impreso según el OCR vale 1,0 y el resto vale 0,0, de modo que la aplicación lo derive
    a revisión. Se ignoran diferencias de mayúsculas, diacríticos, espacios y separadores,
    siempre sobre palabras completas. Los números y las fechas no se arman uniendo líneas.
    El número de documento debe ser igual a un token impreso, con sus mismos separadores, y
    que no tenga forma de fecha. Los campos de catálogo corto (sexo) exigen que tras su
    etiqueta haya un único valor reconocible: con más de una opción impresa valen 0,0. Un
    campo obligatorio sin valor también vale 0,0.

    **Límite conocido:** el cruce confirma que el valor está impreso, no en qué campo lo
    está, y un texto impreso por un atacante también confirma. Sin MRZ no hay otro control
    automático.
    """
    lines = ocr_text.splitlines()
    properties = schema.get("properties", {})
    confidences: dict[str, float] = {}
    for name in dict.fromkeys([*data, *schema.get("required", ())]):
        if name in _INFERRED_FIELDS:
            continue
        value = str(data.get(name) or "")
        rules = properties.get(name, {})
        if rules.get("format") == "date":
            found = _date_in(lines, value)
        elif "enum" in rules or len("".join(_words(value))) == 1:
            found = _labelled_in(lines, _SHORT_FIELD_LABELS.get(name, frozenset()), value)
        elif name in _SINGLE_TOKEN_FIELDS:
            found = _token_in(ocr_text, value)
        else:
            found = _value_in(lines, value)
        confidences[name] = 1.0 if found else 0.0
    return confidences


def _plain(text: str) -> str:
    """Texto sin mayúsculas ni diacríticos."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _words(text: str) -> list[str]:
    """Palabras separadas por espacios o puntuación de etiqueta, sin separadores internos.

    Un punto o un guion dentro de un número no lo parte: `1.234.567-8` es una sola palabra.
    """
    chunks = re.split(r"[\s:;,<|()]+", _plain(text))
    return [word for chunk in chunks if (word := re.sub(r"[\W_]+", "", chunk))]


def _parts(text: str) -> list[str]:
    """Grupos de letras o dígitos: aquí cualquier separador parte (fechas y etiquetas)."""
    return re.findall(r"[^\W_]+", _plain(text))


def _value_in(lines: Sequence[str], value: str) -> bool:
    """`True` si el valor coincide con una secuencia de palabras completas del texto.

    Un valor sin dígitos puede ocupar varias líneas (apellidos); uno con dígitos, no.
    """
    target = "".join(_words(value))
    if not target:
        return False
    if any(char.isdigit() for char in target):
        groups = [_words(line) for line in lines]
    else:
        groups = [[word for line in lines for word in _words(line)]]
    for words in groups:
        for start in range(len(words)):
            joined = ""
            for word in words[start:]:
                joined += word
                if joined == target:
                    return True
                if not target.startswith(joined):
                    break
    return False


def _token_in(text: str, value: str) -> bool:
    """`True` si el valor es, completo y con sus separadores, un token que no es una fecha."""
    tokens = {token.strip(".-/#*") for token in re.split(r"[\s:;,<|()]+", _plain(text))}
    target = _plain(value).strip()
    return bool(target) and not _DATE_SHAPE.fullmatch(target) and target in tokens


def _labelled_in(lines: Sequence[str], labels: frozenset[str], value: str) -> bool:
    """`True` si tras cada etiqueta hay un único valor reconocible y es el buscado.

    El valor se lee en la línea de la etiqueta o, si ahí no hay nada más, solo en la
    siguiente. Dos o más valores impresos (`M/F`, `M o F`, casillas) no permiten saber cuál
    es el dato.
    """
    target = _parts(value)
    if len(target) != 1:
        return False
    rows = [parts for line in lines if (parts := _parts(line))]
    results: list[bool] = []
    for index, parts in enumerate(rows):
        positions = [i for i, part in enumerate(parts) if part in labels]
        if not positions:
            continue
        rest = parts[positions[-1] + 1 :]
        following = index + 1
        if not rest:
            rest = rows[following] if following < len(rows) else []
            if rest != target:
                results.append(False)
                continue
            following += 1
            if following < len(rows) and set(rows[following]) <= _SEX_WORDS:
                results.append(False)
                continue
            results.append(True)
            continue
        results.append([part for part in rest if part in _SEX_WORDS] == target)
    return bool(results) and all(results)


def _date_in(lines: Sequence[str], value: str) -> bool:
    """Busca una fecha ISO, dentro de una línea, como día-mes-año o año-mes-día.

    No se acepta mes-día-año: daría por buena una fecha con día y mes invertidos.
    """
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    day, month, year = parsed.day, parsed.month, parsed.year
    compact = {f"{day:02}{month:02}{year}", f"{year}{month:02}{day:02}"}
    for line in lines:
        parts = _parts(line)
        if compact & set(parts):
            return True
        for window in zip(parts, parts[1:], parts[2:], strict=False):
            if not all(part.isdecimal() for part in window):
                continue
            first, second, third = window
            numbers = (int(first), int(second), int(third))
            if (len(third) == 4 and numbers == (day, month, year)) or (
                len(first) == 4 and numbers == (year, month, day)
            ):
                return True
    return False


_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def sniff_image_type(data: bytes) -> str:
    """Tipo de contenido por bytes mágicos; lo que no sea JPEG ni PNG queda como binario."""
    if data.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if data.startswith(_PNG_MAGIC):
        return "image/png"
    return "application/octet-stream"


def session_of(ref: ObjectRef) -> str:
    """Sesión de una clave `tenants/<t>/sessions/<s>/<ranura>`; vacía si no tiene esa forma."""
    parts = ref.key.split("/")
    if len(parts) != 5 or parts[0] != "tenants" or parts[2] != "sessions":
        return ""
    return parts[3]


__all__ = ["field_confidence", "session_of", "sniff_image_type"]
