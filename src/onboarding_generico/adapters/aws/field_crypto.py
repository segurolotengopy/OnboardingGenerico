"""Claves por inquilino protegidas por KMS, en la tabla `og-{env}-keystore` (ADR-0019).

Ítems: ``branch-key-id=<tenant_id>`` con ``version=V#<n>`` (clave envuelta por KMS) o
``version=DESTROYED`` (lápida). La lápida es definitiva: con ella no se crean claves nuevas.

Los inquilinos del plan dedicado (`OG_DEDICATED_KEY_TENANTS`) usan su CMK
(`alias/og-{env}-tenant-<tid>`); el resto, la de la plataforma (`OG_STORAGE_KMS_KEY_ARN`).
Si falta la que corresponde, es un error: nunca se recurre a la otra. También lo es un
`tier` dedicado fuera de la lista y una clave vigente envuelta con una CMK que no es la
del plan actual: hay que rotarla. La clave de la plataforma nunca se programa para borrado.

El material se cachea en proceso como máximo `KEY_CACHE_MAX_TTL_SECONDS`, por lo que la
destrucción es efectiva en todas las instancias pasado ese plazo.
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from ...config import KEY_CACHE_MAX_TTL_SECONDS, Settings
from ...crypto.envelope import build_aad, hkdf_sha256
from ...crypto.material_cache import AtomicMaterialCache, tenant_cache_key, tenant_cache_prefix
from ...domain.tenancy import DEDICATED_TIERS, require_known_tier
from ...domain.value_objects import TenantId
from ...errors import ConcurrencyError, ConfigurationError, DecryptionError, KeyDestroyedError
from ...ports.config_port import ConfigProvider
from ...ports.crypto import KeyProvider
from ..aead import FORMAT, KEY_BYTES, NONCE_BYTES, TenantKey, key_info, require_aesgcm
from ._client import client, resource
from .persistence import _error_code

TOMBSTONE: Final[str] = "DESTROYED"
#: Vigencia máxima en caché para inquilinos con CMK propia.
DEDICATED_TTL_SECONDS: Final[int] = 60
#: Plazo de KMS antes de destruir una CMK dedicada.
PENDING_WINDOW_DAYS: Final[int] = 30
_MAX_DELETE_ROUNDS: Final[int] = 10
#: versión (4) + nonce + clave de datos + etiqueta (16).
_WRAPPED_BYTES: Final[int] = 4 + NONCE_BYTES + KEY_BYTES + 16

#: Errores de KMS que significan que la clave guardada no puede abrirse.
_UNWRAP_ERRORS: Final[frozenset[str]] = frozenset(
    {
        "AccessDeniedException",
        "DisabledException",
        "IncorrectKeyException",
        "InvalidCiphertextException",
        "KMSInvalidStateException",
        "NotFoundException",
    }
)


def _sort_key(version: int) -> str:
    return f"V#{version:010d}"


def _version_of(item: Mapping[str, Any]) -> int:
    return int(str(item["version"]).removeprefix("V#"))


def _context(tenant_id: TenantId) -> dict[str, str]:
    return {"tenant": tenant_id.value, "purpose": "branch-key"}


class KmsBranchKeyProvider(KeyProvider):
    """Proveedor de claves de AWS: KMS protege una clave versionada por inquilino."""

    __slots__ = ("_cache", "_config", "_settings")

    def __init__(
        self, settings: Settings, cache: AtomicMaterialCache[bytes], config: ConfigProvider
    ) -> None:
        self._config = config
        self._settings = settings
        self._cache = cache

    # -- Claves del inquilino ----------------------------------------------

    def current_key(self, tenant_id: TenantId) -> TenantKey:
        """Versión vigente; crea la primera si el inquilino no tiene ninguna."""
        return self._cached(tenant_id, "current", lambda: self._load_or_create(tenant_id))

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
        """Versión concreta, para leer. Nunca crea."""
        return self._cached(tenant_id, f"v{version}", lambda: self._load(tenant_id, version))

    def _cached(self, tenant_id: TenantId, label: str, loader: Any) -> TenantKey:
        ttl = min(self._settings.key_cache_ttl_seconds, KEY_CACHE_MAX_TTL_SECONDS)
        if self._is_dedicated(tenant_id):
            ttl = min(ttl, DEDICATED_TTL_SECONDS)

        def load() -> bytes:
            key: TenantKey = loader()
            return key.version.to_bytes(8, "big") + key.material

        packed = self._cache.get_or_load(
            tenant_cache_key(tenant_id.value, label), load, ttl_seconds=ttl
        )
        return TenantKey(int.from_bytes(packed[:8], "big"), packed[8:])

    def _load_or_create(self, tenant_id: TenantId) -> TenantKey:
        items = self._live_items(tenant_id)
        if not items:
            created = self._create(tenant_id, 1)
            if created is not None:
                return created
            # Otro proveedor se adelantó: se descarta la clave propia y se lee la suya.
            items = self._live_items(tenant_id)
            if not items:
                raise ConcurrencyError("no se pudo crear la clave del inquilino")
        return self._open(tenant_id, self._checked_current(tenant_id, items))

    def _load(self, tenant_id: TenantId, version: int) -> TenantKey:
        # Una sola lectura consistente: la lápida y las versiones se ven a la vez.
        items = self._live_items(tenant_id)
        item = next((i for i in items if i["version"] == _sort_key(version)), None)
        if item is None:
            raise DecryptionError("la versión de clave no existe", tenant_id=tenant_id.value)
        # Las versiones anteriores solo se leen si la vigente ya corresponde al plan.
        self._checked_current(tenant_id, items)
        return self._open(tenant_id, item)

    def _checked_current(
        self, tenant_id: TenantId, items: list[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        """Versión vigente, siempre que la envuelva la CMK del plan actual."""
        newest = max(items, key=_version_of)
        if newest["kms_key_id"] != self._plan_key(tenant_id):
            raise ConfigurationError(
                "la clave vigente del inquilino no está envuelta con la CMK de su plan: rótela",
                tenant_id=tenant_id.value,
            )
        return newest

    def _open(self, tenant_id: TenantId, item: Mapping[str, Any]) -> TenantKey:
        try:
            response = client("kms", self._settings.region).decrypt(
                CiphertextBlob=base64.b64decode(str(item["wrapped_key"])),
                KeyId=str(item["kms_key_id"]),
                EncryptionContext=_context(tenant_id),
            )
        except Exception as exc:
            if _error_code(exc) not in _UNWRAP_ERRORS:
                raise
            # Sin encadenar: la respuesta de KMS no debe viajar en la excepción.
            raise DecryptionError(
                "no se pudo desenvolver la clave para este tenant", tenant_id=tenant_id.value
            ) from None
        return TenantKey(_version_of(item), bytes(response["Plaintext"]))

    def _create(self, tenant_id: TenantId, version: int) -> TenantKey | None:
        """Crea una versión si no hay lápida ni otra igual. `None` si no se pudo."""
        response = client("kms", self._settings.region).generate_data_key(
            KeyId=self._plan_key(tenant_id),
            KeySpec="AES_256",
            EncryptionContext=_context(tenant_id),
        )
        table = self._table_name()
        names = {"#pk": "branch-key-id"}
        item = {
            "branch-key-id": {"S": tenant_id.value},
            "version": {"S": _sort_key(version)},
            "wrapped_key": {"S": base64.b64encode(response["CiphertextBlob"]).decode("ascii")},
            "kms_key_id": {"S": str(response["KeyId"])},
            "created_at": {"S": datetime.now(UTC).isoformat()},
        }
        operations = [
            {
                "ConditionCheck": {
                    "TableName": table,
                    "Key": {
                        "branch-key-id": {"S": tenant_id.value},
                        "version": {"S": TOMBSTONE},
                    },
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": names,
                }
            },
            {
                "Put": {
                    "TableName": table,
                    "Item": item,
                    "ConditionExpression": "attribute_not_exists(#pk)",
                    "ExpressionAttributeNames": names,
                }
            },
        ]
        try:
            client("dynamodb", self._settings.region).transact_write_items(TransactItems=operations)
        except Exception as exc:
            if _error_code(exc) in {
                "TransactionCanceledException",
                "TransactionConflictException",
            }:
                return None
            raise
        return TenantKey(version, bytes(response["Plaintext"]))

    # -- Puerto ------------------------------------------------------------

    def data_key_for(self, tenant_id: TenantId, *, purpose: str = "field") -> tuple[bytes, bytes]:
        """Clave de datos envuelta con la del inquilino (no con KMS): muere con ella."""
        key = self.current_key(tenant_id)
        plaintext = secrets.token_bytes(KEY_BYTES)
        nonce = secrets.token_bytes(NONCE_BYTES)
        sealed = require_aesgcm()(self._wrapping_key(tenant_id, key, purpose)).encrypt(
            nonce, plaintext, self._wrapping_aad(tenant_id, key.version, purpose)
        )
        return plaintext, key.version.to_bytes(4, "big") + nonce + sealed

    def unwrap(self, tenant_id: TenantId, wrapped_key: bytes, *, purpose: str = "field") -> bytes:
        aesgcm = require_aesgcm()
        from cryptography.exceptions import InvalidTag

        if len(wrapped_key) != _WRAPPED_BYTES:
            raise DecryptionError("clave envuelta con longitud inválida")
        version = int.from_bytes(wrapped_key[:4], "big")
        key = self.key_for_version(tenant_id, version)
        try:
            plaintext: bytes = aesgcm(self._wrapping_key(tenant_id, key, purpose)).decrypt(
                wrapped_key[4 : 4 + NONCE_BYTES],
                wrapped_key[4 + NONCE_BYTES :],
                self._wrapping_aad(tenant_id, version, purpose),
            )
        except InvalidTag:
            raise DecryptionError(
                "no se pudo desenvolver la clave para este tenant", tenant_id=tenant_id.value
            ) from None
        return plaintext

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        """Clave determinista, siempre de la versión 1: rotar no invalida los índices."""
        self.current_key(tenant_id)  # garantiza que la versión 1 exista
        key = self.key_for_version(tenant_id, 1)
        info = key_info(tenant_id, "derive", 1, purpose)
        return hkdf_sha256(key.material, info=info, length=length)

    def rotate(self, tenant_id: TenantId) -> str:
        """Crea la versión siguiente y conserva las anteriores. Es manual."""
        last = max((_version_of(i) for i in self._live_items(tenant_id)), default=0)
        created = self._create(tenant_id, last + 1)
        self._invalidate(tenant_id)
        if created is not None:
            return f"v{created.version}"
        newest = max((_version_of(i) for i in self._live_items(tenant_id)), default=0)
        if newest <= last:
            raise ConcurrencyError("no se pudo rotar la clave del inquilino")
        return f"v{newest}"

    def shred_tenant_key(self, tenant_id: TenantId) -> bool:
        """Destrucción definitiva. Repetible tras un fallo parcial."""
        # 1. La lápida primero: desde aquí nadie crea claves para este inquilino.
        try:
            self._table().put_item(
                Item={
                    "branch-key-id": tenant_id.value,
                    "version": TOMBSTONE,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                ConditionExpression="attribute_not_exists(#pk)",
                ExpressionAttributeNames={"#pk": "branch-key-id"},
            )
        except Exception as exc:
            if _error_code(exc) != "ConditionalCheckFailedException":
                raise
        # 2. Borrar las versiones y releer hasta que no quede ninguna.
        for _ in range(_MAX_DELETE_ROUNDS):
            versions = [i for i in self._items(tenant_id) if i["version"] != TOMBSTONE]
            if not versions:
                break
            for item in versions:
                self._table().delete_item(
                    Key={"branch-key-id": tenant_id.value, "version": item["version"]}
                )
        else:
            raise ConcurrencyError("quedan versiones de clave sin borrar: repita la destrucción")
        self._invalidate(tenant_id)
        if self._is_dedicated(tenant_id):
            self._schedule_cmk_deletion(tenant_id)
        return True

    def is_shredded(self, tenant_id: TenantId) -> bool:
        return self._get(tenant_id, TOMBSTONE) is not None

    # -- Interno -----------------------------------------------------------

    def _is_dedicated(self, tenant_id: TenantId) -> bool:
        return tenant_id.value in self._settings.dedicated_key_tenants

    def _dedicated_alias(self, tenant_id: TenantId) -> str:
        return f"alias/{self._settings.resource_name('tenant')}-{tenant_id.value}"

    def _platform_key(self) -> str:
        arn = self._settings.storage_kms_key_arn
        if not arn.startswith("arn:"):
            raise ConfigurationError(
                "falta OG_STORAGE_KMS_KEY_ARN con el ARN de la clave de la plataforma",
                variable="OG_STORAGE_KMS_KEY_ARN",
            )
        if ":alias/" in arn:
            return str(self._describe(arn)["Arn"])
        return arn

    def _describe(self, key_id: str) -> Mapping[str, Any]:
        kms = client("kms", self._settings.region)
        metadata: Mapping[str, Any] = kms.describe_key(KeyId=key_id)["KeyMetadata"]
        return metadata

    def _dedicated_metadata(self, tenant_id: TenantId) -> Mapping[str, Any]:
        """CMK del alias dedicado; nunca puede ser la de la plataforma."""
        platform = self._platform_key()
        metadata = self._describe(self._dedicated_alias(tenant_id))
        if metadata["Arn"] == platform:
            raise ConfigurationError(
                "el alias dedicado apunta a la clave de la plataforma",
                tenant_id=tenant_id.value,
            )
        return metadata

    def _plan_key(self, tenant_id: TenantId) -> str:
        """ARN de la CMK que corresponde al plan actual del inquilino."""
        config = self._config.get_tenant_config(tenant_id)
        require_known_tier(tenant_id, config)
        if self._is_dedicated(tenant_id):
            return str(self._dedicated_metadata(tenant_id)["Arn"])
        if str(config.get("tier") or "").lower() in DEDICATED_TIERS:
            raise ConfigurationError(
                "el inquilino es de plan dedicado y falta en OG_DEDICATED_KEY_TENANTS",
                tenant_id=tenant_id.value,
                variable="OG_DEDICATED_KEY_TENANTS",
            )
        return self._platform_key()

    def _schedule_cmk_deletion(self, tenant_id: TenantId) -> None:
        metadata = self._dedicated_metadata(tenant_id)
        if metadata["KeyState"] == "PendingDeletion":
            return
        try:
            client("kms", self._settings.region).schedule_key_deletion(
                KeyId=metadata["Arn"], PendingWindowInDays=PENDING_WINDOW_DAYS
            )
        except Exception as exc:
            if (
                _error_code(exc) == "KMSInvalidStateException"
                and self._describe(metadata["Arn"])["KeyState"] == "PendingDeletion"
            ):
                return
            raise

    def _table_name(self) -> str:
        return self._settings.resource_name("keystore")

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(self._table_name())

    def _get(self, tenant_id: TenantId, version: str) -> Mapping[str, Any] | None:
        response = self._table().get_item(
            Key={"branch-key-id": tenant_id.value, "version": version}, ConsistentRead=True
        )
        item: Mapping[str, Any] | None = response.get("Item")
        return item

    def _items(self, tenant_id: TenantId) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": "#pk = :pk",
                "ExpressionAttributeNames": {"#pk": "branch-key-id"},
                "ExpressionAttributeValues": {":pk": tenant_id.value},
                "ConsistentRead": True,
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._table().query(**kwargs)
            items.extend(response.get("Items", []))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return items

    def _live_items(self, tenant_id: TenantId) -> list[Mapping[str, Any]]:
        """Versiones existentes; con lápida, `KeyDestroyedError`."""
        items = self._items(tenant_id)
        if any(item["version"] == TOMBSTONE for item in items):
            raise self._destroyed(tenant_id)
        return items

    @staticmethod
    def _destroyed(tenant_id: TenantId) -> KeyDestroyedError:
        return KeyDestroyedError(
            "el material de clave del tenant fue destruido", tenant_id=tenant_id.value
        )

    def _invalidate(self, tenant_id: TenantId) -> None:
        self._cache.invalidate_prefix(tenant_cache_prefix(tenant_id.value))

    def _wrapping_key(self, tenant_id: TenantId, key: TenantKey, purpose: str) -> bytes:
        info = key_info(tenant_id, "wrap", key.version, purpose)
        return hkdf_sha256(key.material, info=info, length=KEY_BYTES)

    @staticmethod
    def _wrapping_aad(tenant_id: TenantId, version: int, purpose: str) -> bytes:
        context = {"key_version": str(version), "purpose": purpose}
        return build_aad(tenant_id, context=context, version=FORMAT)


__all__ = ["KmsBranchKeyProvider"]
