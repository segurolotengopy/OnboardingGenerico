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
from .tenancy import DEFAULT_TENANT_CONFIG, normalize_jurisdiction

#: Años por jurisdicción. Sin verificar con asesoría legal (ver la advertencia del módulo).
#: El comercio solo puede alargarlos.
UNVERIFIED_KYC_FILE_YEARS: Final[Mapping[str, int]] = {"BO": 10, "MX": 10, "PY": 5, "EU": 5}

#: Estados miembros de la Unión Europea (códigos ISO 3166-1 alfa-2; Grecia es `GR`), según la
#: lista de 27 países publicada en european-union.europa.eu. Resuelven al plazo de `EU`. No
#: incluye el Espacio Económico Europeo ni las extensiones nacionales del plazo.
EU_MEMBER_STATES: Final[frozenset[str]] = frozenset(
    {
        "AT",
        "BE",
        "BG",
        "CY",
        "CZ",
        "DE",
        "DK",
        "EE",
        "ES",
        "FI",
        "FR",
        "GR",
        "HR",
        "HU",
        "IE",
        "IT",
        "LT",
        "LU",
        "LV",
        "MT",
        "NL",
        "PL",
        "PT",
        "RO",
        "SE",
        "SI",
        "SK",
    }
)

#: Tope del plazo propio en la UE: 10 años en días. Tampoco está verificado con asesoría legal.
_MAX_EU_DAYS: Final[int] = 3_653

#: Antigüedad, desde la creación, a partir de la cual un expediente sin aviso de fin de relación
#: figura en el informe de la purga. Solo informa: no acorta ni hace correr ningún plazo.
UNNOTIFIED_ALERT_DAYS: Final[int] = 365

#: Tope técnico del plazo propio: el mismo que admite el alta.
MAX_OWN_DAYS: Final[int] = 36_500


def _add_years(moment: datetime, years: int) -> datetime:
    """Suma años de calendario; un 29 de febrero sin equivalente pasa al 1 de marzo."""
    try:
        return moment.replace(year=moment.year + years)
    except ValueError:
        return moment.replace(year=moment.year + years, month=3, day=1)


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    """Si el comercio está obligado a conservar el expediente y por cuánto tiempo.

    Rige el mayor entre el plazo del país (`years`, 0 si la tabla no lo tiene) y el propio del
    comercio (`days`, 0 si no configuró uno). Al comercio no obligado no le rige el del país
    (`years` es 0), pero sí el propio si lo declaró.
    """

    regulated: bool
    years: int
    days: int = 0

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> RetentionPolicy:
        """Lee `jurisdiction`, `retention.kyc_file_retention_days` y `retention.regulated_entity`.

        Se presume obligado salvo `regulated_entity` igual al booleano `False`. El plazo propio
        tiene un solo nombre: otro campo para lo mismo (`kyc_file_years`, o `min_years` distinto
        del valor por defecto que trae toda configuración) invalida la configuración.
        """
        jurisdiction = config.get("jurisdiction")
        if not isinstance(jurisdiction, str):
            raise ConfigurationError("jurisdicción ausente o inválida", field="jurisdiction")
        jurisdiction = normalize_jurisdiction(jurisdiction)
        retention = config.get("retention", {})
        if not isinstance(retention, Mapping):
            raise ConfigurationError("'retention' debe ser un objeto", field="retention")
        default_min = DEFAULT_TENANT_CONFIG["retention"]["min_years"]
        if "kyc_file_years" in retention or retention.get("min_years", default_min) != default_min:
            raise ConfigurationError(
                "el plazo propio solo se configura en 'kyc_file_retention_days'",
                field="retention",
            )
        in_eu = jurisdiction == "EU" or jurisdiction in EU_MEMBER_STATES
        years = UNVERIFIED_KYC_FILE_YEARS.get("EU" if in_eu else jurisdiction, 0)
        days = retention.get("kyc_file_retention_days", 0)
        if "kyc_file_retention_days" in retention:
            ceiling = _MAX_EU_DAYS if in_eu else MAX_OWN_DAYS
            if type(days) is not int or not 1 <= days <= ceiling:
                raise ConfigurationError(
                    "plazo propio de retención fuera de rango",
                    field="retention.kyc_file_retention_days",
                )
        if not years and not days:
            raise ConfigurationError(
                "no hay plazo de retención para la jurisdicción", field="jurisdiction"
            )
        if retention.get("regulated_entity") is False:
            return cls(regulated=False, years=0, days=days)
        return cls(regulated=True, years=years, days=days)

    def purgeable_from(self, created_at: datetime, ended_at: datetime | None) -> datetime | None:
        """Desde cuándo se puede purgar el expediente; `None` si no hay fin de relación.

        Una fecha tan lejana que el plazo sale del calendario es un dato inválido.
        """
        if ended_at is None:
            return None
        try:
            start = max(created_at, ended_at)
            return max(_add_years(start, self.years), start + timedelta(days=self.days))
        except (ValueError, OverflowError) as exc:
            raise ValidationError(
                "fecha de fin de relación fuera de rango", field="relationship_ended_at"
            ) from exc


__all__ = [
    "EU_MEMBER_STATES",
    "MAX_OWN_DAYS",
    "UNNOTIFIED_ALERT_DAYS",
    "UNVERIFIED_KYC_FILE_YEARS",
    "RetentionPolicy",
]
