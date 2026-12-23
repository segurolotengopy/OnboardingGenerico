"""Configuración de inquilinos y autorización sobre la tabla del núcleo (`og-{env}-core`).

Modelo de claves (doc 03 §4.2):

- ``TENANT#<tid>`` / ``META``: configuración del inquilino, en JSON de texto (el recurso de
  `boto3` rechaza `float`, y los umbrales lo son).
- ``TENANT#<tid>`` / ``GRANT#<principal>``: acciones concedidas a un principal.
- ``PLATFORM#CONFIG`` / ``KEY#<clave>``: configuración de plataforma.

Las lecturas son consistentes y sin caché: suspender un inquilino o revocar un permiso tiene
efecto en la petición siguiente. Cada lectura comprueba que el ítem pertenece al inquilino
pedido, además de la clave de partición.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from ...config import Settings
from ...domain.enums import DecisionIssuer
from ...domain.tenancy import (
    DEDICATED_TIERS,
    DEFAULT_TENANT_CONFIG,
    KNOWN_TIERS,
    prohibits_delegation,
)
from ...domain.value_objects import TenantId
from ...errors import AuthorizationError, ConfigurationError, TenantIsolationError
from ...ports.config_port import AuthorizationProvider, ConfigProvider
from ..inmemory.security import InMemoryAuthorizationProvider
from ._client import resource
from .persistence import _pk


def require_known_tier(tenant_id: TenantId, config: Mapping[str, Any]) -> None:
    tier = config.get("tier")
    if tier is not None and (not isinstance(tier, str) or tier.lower() not in KNOWN_TIERS):
        raise ConfigurationError("plan del inquilino desconocido", tenant_id=tenant_id.value)


def tenant_config_item(tenant_id: TenantId, config: Mapping[str, Any]) -> dict[str, Any]:
    """Ítem `META`; `config` ya viene combinada con la configuración por defecto."""
    return {
        "PK": _pk(tenant_id),
        "SK": "META",
        "tenant_id": tenant_id.value,
        "config": json.dumps(dict(config), sort_keys=True),
    }


def grant_item(principal: str, tenant_id: TenantId, actions: Iterable[str]) -> dict[str, Any]:
    return {
        "PK": _pk(tenant_id),
        "SK": f"GRANT#{principal}",
        "tenant_id": tenant_id.value,
        "principal": principal,
        "actions": sorted(actions),
    }


class _CoreTable:
    """Acceso a la tabla del núcleo con verificación del inquilino al leer."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("core")
        )

    def _tenant_item(self, tenant_id: TenantId, sort_key: str) -> Mapping[str, Any] | None:
        response = self._table().get_item(
            Key={"PK": _pk(tenant_id), "SK": sort_key}, ConsistentRead=True
        )
        item: Mapping[str, Any] | None = response.get("Item")
        if item is None:
            return None
        if item.get("tenant_id") != tenant_id.value:
            raise TenantIsolationError(
                "el ítem leído pertenece a otro inquilino", tenant_id=tenant_id.value
            )
        return item


class DynamoDbConfigProvider(_CoreTable, ConfigProvider):
    """Configuración no secreta, con el mismo criterio que el adaptador en memoria."""

    __slots__ = ()

    def get(self, key: str, default: str | None = None) -> str | None:
        response = self._table().get_item(Key={"PK": "PLATFORM#CONFIG", "SK": f"KEY#{key}"})
        item = response.get("Item")
        return str(item["value"]) if item else default

    def _stored(self, tenant_id: TenantId) -> dict[str, Any] | None:
        item = self._tenant_item(tenant_id, "META")
        if item is None:
            return None
        stored: dict[str, Any] = json.loads(str(item["config"]))
        return stored

    def get_tenant_config(self, tenant_id: TenantId) -> Mapping[str, Any]:
        stored = self._stored(tenant_id)
        if stored is None:
            raise ConfigurationError("el tenant no está configurado", tenant_id=tenant_id.value)
        require_known_tier(tenant_id, stored)
        return {**DEFAULT_TENANT_CONFIG, **stored}

    def get_thresholds(self, tenant_id: TenantId) -> Mapping[str, float]:
        thresholds = self.get_tenant_config(tenant_id).get("thresholds", {})
        return {str(k): float(v) for k, v in dict(thresholds).items()}

    def get_decision_issuer(self, tenant_id: TenantId) -> DecisionIssuer:
        config = self.get_tenant_config(tenant_id)
        issuer = DecisionIssuer(
            str(config.get("decision_issuer", DecisionIssuer.SIGNALS_ONLY.value))
        )
        # Art. 32(II) del Instructivo UIF: en Bolivia la Debida Diligencia no se delega.
        if prohibits_delegation(config.get("jurisdiction")) and issuer is DecisionIssuer.MIDDLEWARE:
            raise ConfigurationError(
                "un tenant con jurisdicción BO no admite 'MIDDLEWARE' como emisor del veredicto",
                tenant_id=tenant_id.value,
                jurisdiction="BO",
            )
        return issuer

    def is_tenant_active(self, tenant_id: TenantId) -> bool:
        stored = self._stored(tenant_id)
        # Solo un booleano real: `"false"` es verdadero como texto y no debe activar a nadie.
        return stored is not None and stored.get("active", True) is True

    def put_tenant_config(
        self, tenant_id: TenantId, config: Mapping[str, Any] | None = None
    ) -> None:
        """Alta o reemplazo de la configuración (aprovisionamiento, fuera del puerto)."""
        require_known_tier(tenant_id, config or {})
        self._table().put_item(
            Item=tenant_config_item(tenant_id, {**DEFAULT_TENANT_CONFIG, **(config or {})})
        )


class DynamoDbAuthorizationProvider(_CoreTable, AuthorizationProvider):
    """Concesiones explícitas por inquilino. Lo que no está concedido, se deniega."""

    __slots__ = ()

    def authorize(self, principal: str, tenant_id: TenantId, action: str) -> bool:
        item = self._tenant_item(tenant_id, f"GRANT#{principal}")
        if item is None or item.get("principal") != principal:
            return False
        # Un ítem mal formado (texto, mapa) no concede nada: `in` sobre texto es de subcadena.
        actions = item.get("actions")
        if not isinstance(actions, (list, set, frozenset)):
            return False
        return all(isinstance(a, str) for a in actions) and action in actions

    def assert_authorized(self, principal: str, tenant_id: TenantId, action: str) -> None:
        if not self.authorize(principal, tenant_id, action):
            raise AuthorizationError(
                "el principal no está autorizado para esta acción sobre el tenant",
                principal=principal,
                tenant_id=tenant_id.value,
                action=action,
            )

    def put_grant(self, principal: str, tenant_id: TenantId, actions: Iterable[str]) -> None:
        """Reemplaza las acciones de un principal (aprovisionamiento, fuera del puerto)."""
        resolved = set(actions)
        unknown = resolved - InMemoryAuthorizationProvider.ACTIONS
        if unknown:
            raise ConfigurationError("acciones desconocidas", actions=sorted(unknown))
        self._table().put_item(Item=grant_item(principal, tenant_id, resolved))


__all__ = [
    "DEDICATED_TIERS",
    "KNOWN_TIERS",
    "DynamoDbAuthorizationProvider",
    "DynamoDbConfigProvider",
]
