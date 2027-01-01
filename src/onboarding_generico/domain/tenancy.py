"""Reglas de tenencia: configuración por defecto, planes y acciones que se pueden conceder.

Las comparten los adaptadores y el alta de inquilinos; no dependen de ningún proveedor.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any, Final

from ..errors import ConfigurationError
from .enums import DecisionIssuer
from .value_objects import TenantId

#: Configuración por defecto de un tenant nuevo. Deliberadamente conservadora:
#: `SIGNALS_ONLY` es el único emisor compatible con todas las jurisdicciones.
DEFAULT_TENANT_CONFIG: dict[str, Any] = {
    "active": True,
    "jurisdiction": "MX",
    "decision_issuer": DecisionIssuer.SIGNALS_ONLY.value,
    "thresholds": {
        "face_match_min": 0.82,
        "face_match_grey_band_low": 0.74,
        "liveness_min": 0.90,
        "ocr_min_field_confidence": 0.85,
        "forgery_max_score": 0.30,
        "require_mrz": True,
    },
    "retention": {"inherits_from": "jurisdiction", "min_years": 5},
}

#: Planes admitidos en `tier`. La CMK propia la decide `OG_DEDICATED_KEY_TENANTS`; aquí solo se
#: rechaza un valor mal escrito, para que no pase por plan compartido.
DEDICATED_TIERS: Final[frozenset[str]] = frozenset({"premium", "dedicated", "dedicado"})
KNOWN_TIERS: Final[frozenset[str]] = DEDICATED_TIERS | {"standard", "regulado", "regulated"}

#: Jurisdicciones donde el sujeto obligado no puede delegar la Debida Diligencia
#: (Bolivia: art. 32(II) del Instructivo UIF).
DELEGATION_PROHIBITED_JURISDICTIONS: Final[frozenset[str]] = frozenset({"BO"})


def normalize_jurisdiction(jurisdiction: str) -> str:
    """Forma canónica: las reglas por país no dependen de espacios ni de mayúsculas."""
    return jurisdiction.strip().upper()


def prohibits_delegation(jurisdiction: object) -> bool:
    """`True` si la jurisdicción no admite `MIDDLEWARE`, sin importar espacios ni mayúsculas."""
    return (
        isinstance(jurisdiction, str)
        and normalize_jurisdiction(jurisdiction) in DELEGATION_PROHIBITED_JURISDICTIONS
    )


def require_valid_jurisdiction(tenant_id: TenantId, config: Mapping[str, Any]) -> None:
    """Rechaza una jurisdicción que no sean dos letras ASCII, sin contar los espacios.

    Con letras de otro alfabeto o caracteres invisibles, `BO` pasaría por «otro país».
    """
    jurisdiction = config.get("jurisdiction")
    if not isinstance(jurisdiction, str) or not re.fullmatch(r"[A-Za-z]{2}", jurisdiction.strip()):
        raise ConfigurationError("jurisdicción del inquilino inválida", tenant_id=tenant_id.value)


#: Campos de la configuración que no son secretos: se muestran y quedan en el registro.
PUBLIC_CONFIG_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "active",
        "suspension_id",
        "jurisdiction",
        "decision_issuer",
        "thresholds",
        "retention",
        "tier",
    }
)

#: Acciones del contrato de API.
TENANT_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "session:create",
        "session:read",
        "session:submit_artifact",
        "session:decide",
        "subjects:lifecycle",
        "review:read",
        "review:resolve",
        "tenant:purge",
        "flow:publish",
    }
)

#: Quien pide altas no resuelve sus revisiones: son dos clientes distintos.
REQUESTER_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "session:create",
        "session:read",
        "session:submit_artifact",
        "session:decide",
        "subjects:lifecycle",
    }
)
REVIEWER_ACTIONS: Final[frozenset[str]] = frozenset({"review:read", "review:resolve"})

#: Principal interno de la purga y del vencimiento de sesiones.
PURGE_PRINCIPAL: Final[str] = "svc-gdpr"
PURGE_ACTIONS: Final[frozenset[str]] = frozenset({"tenant:purge"})


def require_known_tier(tenant_id: TenantId, config: Mapping[str, Any]) -> None:
    """Rechaza un `tier` mal escrito, para que no pase por plan compartido."""
    tier = config.get("tier")
    if tier is not None and (not isinstance(tier, str) or tier.lower() not in KNOWN_TIERS):
        raise ConfigurationError("plan del inquilino desconocido", tenant_id=tenant_id.value)


def merge_tenant_config(*layers: Mapping[str, Any]) -> dict[str, Any]:
    """Combina la configuración por defecto con las capas dadas, de menor a mayor prioridad.

    Los umbrales se combinan clave a clave: un juego parcial no reemplaza a los demás.
    """
    merged: dict[str, Any] = copy.deepcopy(DEFAULT_TENANT_CONFIG)
    for layer in layers:
        thresholds = {**merged.get("thresholds", {}), **dict(layer.get("thresholds") or {})}
        merged.update(copy.deepcopy(dict(layer)))
        merged["thresholds"] = thresholds
    return merged


def read_thresholds(stored: Mapping[str, Any]) -> dict[str, float]:
    """Umbrales guardados tal como los lee el motor de decisión, en cualquier almacén.

    `require_mrz` solo se apaga con un `False` booleano: cualquier otro valor escrito a mano
    (`0`, `"false"`, nulo, una lista) deja el control encendido sin impedir la decisión.
    """
    return {
        str(name): value is not False if name == "require_mrz" else float(value)
        for name, value in stored.items()
    }


__all__ = [
    "DEDICATED_TIERS",
    "DEFAULT_TENANT_CONFIG",
    "DELEGATION_PROHIBITED_JURISDICTIONS",
    "KNOWN_TIERS",
    "PUBLIC_CONFIG_FIELDS",
    "PURGE_ACTIONS",
    "PURGE_PRINCIPAL",
    "REQUESTER_ACTIONS",
    "REVIEWER_ACTIONS",
    "TENANT_ACTIONS",
    "merge_tenant_config",
    "normalize_jurisdiction",
    "prohibits_delegation",
    "require_known_tier",
    "require_valid_jurisdiction",
]
