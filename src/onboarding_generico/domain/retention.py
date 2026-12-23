"""Regla de retención legal del expediente de identificación (doc 12 §3 y §5).

**Advertencia: los plazos de esta tabla no están verificados con asesoría legal.** Son valores de
configuración tomados del doc 12 §3, no un hecho legal. Se deben confirmar antes de tratar
expedientes reales.

El plazo corre desde el fin de la relación comercial, que solo conoce el responsable: sin ese
dato el plazo no vence nunca. Una configuración que no se entiende no autoriza a borrar nada.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from ..errors import ConfigurationError, ValidationError

#: Años por jurisdicción. Sin verificar con asesoría legal (ver la advertencia del módulo).
#: El comercio solo puede alargarlos.
UNVERIFIED_KYC_FILE_YEARS: Final[Mapping[str, int]] = {"BO": 10, "MX": 10, "PY": 5, "EU": 5}

#: Tope de la prolongación por jurisdicción. Tampoco está verificado con asesoría legal.
_MAX_YEARS_BY_JURISDICTION: Final[Mapping[str, int]] = {"EU": 10}

#: Tope técnico para las demás: evita fechas fuera del calendario por un valor mal escrito.
_MAX_YEARS: Final[int] = 100


def _add_years(moment: datetime, years: int) -> datetime:
    """Suma años de calendario; un 29 de febrero sin equivalente pasa al 1 de marzo."""
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:
        return moment.replace(year=moment.year + years, month=3, day=1)


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Si el comercio está obligado a conservar el expediente y por cuántos años."""

    regulated: bool
    years: int

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> RetentionPolicy:
        """Lee `jurisdiction`, `retention.kyc_file_years` y `retention.regulated_entity`.

        Se presume obligado salvo `regulated_entity` igual al booleano `False`. `min_years` se
        ignora: se mezcla en toda configuración y no prueba que el comercio lo eligiera.
        """
        jurisdiction = config.get("jurisdiction")
        if not isinstance(jurisdiction, str) or jurisdiction not in UNVERIFIED_KYC_FILE_YEARS:
            raise ConfigurationError(
                "no hay plazo de retención para la jurisdicción", field="jurisdiction"
            )
        retention = config.get("retention", {})
        if not isinstance(retention, Mapping):
            raise ConfigurationError("'retention' debe ser un objeto", field="retention")
        floor = UNVERIFIED_KYC_FILE_YEARS[jurisdiction]
        years = retention.get("kyc_file_years", floor)
        ceiling = _MAX_YEARS_BY_JURISDICTION.get(jurisdiction, _MAX_YEARS)
        if type(years) is not int or not floor <= years <= ceiling:
            raise ConfigurationError(
                "plazo de retención fuera de rango para la jurisdicción",
                field="retention.kyc_file_years",
            )
        if retention.get("regulated_entity") is False:
            return cls(regulated=False, years=0)
        return cls(regulated=True, years=years)

    def purgeable_from(self, created_at: datetime, ended_at: datetime | None) -> datetime | None:
        """Desde cuándo se puede purgar el expediente; `None` si no hay fin de relación.

        Una fecha tan lejana que el plazo sale del calendario es un dato inválido.
        """
        if ended_at is None:
            return None
        try:
            return _add_years(max(created_at, ended_at), self.years)
        except (ValueError, OverflowError) as exc:
            raise ValidationError(
                "fecha de fin de relación fuera de rango", field="relationship_ended_at"
            ) from exc

    def created_before(self, now: datetime) -> datetime:
        """Cota exclusiva de creación: un expediente creado después no puede haber vencido."""
        return _add_years(now, -self.years) + timedelta(microseconds=1)


__all__ = ["UNVERIFIED_KYC_FILE_YEARS", "RetentionPolicy"]
