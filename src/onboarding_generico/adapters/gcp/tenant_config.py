"""Configuración de inquilinos y autorización sobre Firestore.

Misma semántica que `adapters/aws/tenant_config.py`. Esquema de documentos que se lee (y que
el alta de inquilinos en Google debe escribir). Todo vive en la base de plataforma
(`firestore_platform_database`), que la API y la purga solo leen (ADR-0023):

- ``tenants/{tenant_id}/meta/config``: configuración del inquilino.

  - ``tenant_id`` (texto): el mismo de la ruta.
  - ``config`` (texto): objeto JSON ya combinado con la configuración por defecto, como en AWS.
- ``tenants/{tenant_id}/grants/{principal}``: acciones concedidas a un principal.

  - ``tenant_id`` (texto): el mismo de la ruta.
  - ``principal`` (texto): el mismo identificador del documento. No admite ``/``.
  - ``actions`` (lista de texto): acciones de `domain.tenancy.TENANT_ACTIONS`.
- ``platform_config/{clave con ':' en vez de '/'}``: configuración de plataforma.

  - ``value`` (texto). Por ejemplo, la clave ``google/clients/<sub>/tenant_id`` es el
    documento ``platform_config/google:clients:<sub>:tenant_id``.

Aquí no se lee ningún directorio de inquilinos. Escribir en subcolecciones no crea el
documento ``tenants/{tenant_id}``, de modo que el alta no puede listar inquilinos a partir de
esa colección sin escribir un directorio propio.

Las lecturas son sin caché: suspender un inquilino o revocar un permiso tiene efecto en la
petición siguiente. Cada lectura de un inquilino comprueba que el documento le pertenece,
además de la ruta.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from ...config import Settings
from ...domain.enums import DecisionIssuer
from ...domain.tenancy import (
    DEFAULT_TENANT_CONFIG,
    TENANT_ACTIONS,
    prohibits_delegation,
    require_known_tier,
    require_valid_jurisdiction,
)
from ...domain.value_objects import TenantId
from ...errors import AuthorizationError, ConfigurationError
from ...observability import tenant_scope_error
from ...ports.config_port import AuthorizationProvider, ConfigProvider
from ._client import firestore_client


def _is_document_id(value: str) -> bool:
    """`True` si el texto es un único segmento de ruta válido en Firestore."""
    reserved = value.startswith("__") and value.endswith("__")
    return value not in ("", ".", "..") and "/" not in value and not reserved


def platform_document_id(key: str) -> str:
    """Identificador del documento de una clave de plataforma.

    Rechaza las claves que ya traen ``:`` para que dos claves distintas no caigan en el mismo
    documento.
    """
    if ":" in key or any(segment in ("", ".", "..") for segment in key.split("/")):
        raise ConfigurationError("clave de configuración no válida", field="key")
    document_id = key.replace("/", ":")
    if not _is_document_id(document_id):
        raise ConfigurationError("clave de configuración no válida", field="key")
    return document_id


def tenant_config_document(tenant_id: TenantId, config: Mapping[str, Any]) -> dict[str, Any]:
    """Documento de configuración; `config` ya viene combinada con la de por defecto."""
    return {"tenant_id": tenant_id.value, "config": json.dumps(dict(config), sort_keys=True)}


def grant_document(principal: str, tenant_id: TenantId, actions: Iterable[str]) -> dict[str, Any]:
    return {"tenant_id": tenant_id.value, "principal": principal, "actions": sorted(actions)}


class _FirestoreDocuments:
    """Acceso a Firestore con verificación del inquilino al leer."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _reader(self) -> Any:
        """Base de plataforma, para leer: es todo lo que el runtime puede hacer en ella."""
        return firestore_client(
            self._settings.gcp_project, self._settings.firestore_platform_database
        )

    def _writer(self) -> Any:
        """Base de plataforma, para escribir: solo el alta (IAM rechaza al runtime, ADR-0023)."""
        return firestore_client(
            self._settings.gcp_project, self._settings.firestore_platform_database
        )

    @staticmethod
    def _tenant_reference(db: Any, tenant_id: TenantId, collection: str, document_id: str) -> Any:
        root = db.collection("tenants").document(tenant_id.value)
        return root.collection(collection).document(document_id)

    def _tenant_document(
        self, tenant_id: TenantId, collection: str, document_id: str
    ) -> Mapping[str, Any] | None:
        snapshot = self._tenant_reference(self._reader(), tenant_id, collection, document_id).get()
        if not snapshot.exists:
            return None
        data: Mapping[str, Any] = snapshot.to_dict() or {}
        if data.get("tenant_id") != tenant_id.value:
            raise tenant_scope_error(
                "el documento leído pertenece a otro inquilino", tenant_id=tenant_id.value
            )
        return data


class FirestoreConfigProvider(_FirestoreDocuments, ConfigProvider):
    """Configuración no secreta, con el mismo criterio que el adaptador de AWS."""

    __slots__ = ()

    def get(self, key: str, default: str | None = None) -> str | None:
        document_id = platform_document_id(key)
        snapshot = self._reader().collection("platform_config").document(document_id).get()
        if not snapshot.exists:
            return default
        value = (snapshot.to_dict() or {})["value"]
        # Un valor nulo, vacío o que no es texto equivale a clave ausente.
        return value if isinstance(value, str) and value else default

    def _stored(self, tenant_id: TenantId) -> dict[str, Any] | None:
        data = self._tenant_document(tenant_id, "meta", "config")
        if data is None:
            return None
        stored: dict[str, Any] = json.loads(str(data["config"]))
        return stored

    def get_tenant_config(self, tenant_id: TenantId) -> Mapping[str, Any]:
        stored = self._stored(tenant_id)
        if stored is None:
            raise ConfigurationError("el tenant no está configurado", tenant_id=tenant_id.value)
        require_known_tier(tenant_id, stored)
        merged = {**DEFAULT_TENANT_CONFIG, **stored}
        require_valid_jurisdiction(tenant_id, merged)
        return merged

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
        self._tenant_reference(self._writer(), tenant_id, "meta", "config").set(
            tenant_config_document(tenant_id, {**DEFAULT_TENANT_CONFIG, **(config or {})})
        )


class FirestoreAuthorizationProvider(_FirestoreDocuments, AuthorizationProvider):
    """Concesiones explícitas por inquilino. Lo que no está concedido, se deniega."""

    __slots__ = ()

    def authorize(self, principal: str, tenant_id: TenantId, action: str) -> bool:
        # Un principal que no puede ser identificador de documento no tiene concesiones.
        if not _is_document_id(principal):
            return False
        data = self._tenant_document(tenant_id, "grants", principal)
        if data is None or data.get("principal") != principal:
            return False
        # Un documento mal formado (texto, mapa) no concede nada: `in` sobre texto es de
        # subcadena.
        actions = data.get("actions")
        if not isinstance(actions, list):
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
        unknown = resolved - TENANT_ACTIONS
        if unknown:
            raise ConfigurationError("acciones desconocidas", actions=sorted(unknown))
        if not _is_document_id(principal):
            raise ConfigurationError("principal no válido", field="principal")
        self._tenant_reference(self._writer(), tenant_id, "grants", principal).set(
            grant_document(principal, tenant_id, resolved)
        )


__all__ = [
    "FirestoreAuthorizationProvider",
    "FirestoreConfigProvider",
    "grant_document",
    "platform_document_id",
    "tenant_config_document",
]
