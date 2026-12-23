"""Claves por inquilino en Firestore, envueltas por Cloud KMS (ADR-0022).

Documentos: ``tenants/{t}/keys/{version}`` (clave envuelta por KMS) o
``tenants/{t}/keys/DESTROYED`` (lápida). La lápida es definitiva: con ella no se crean claves
nuevas.

Cada inquilino usa su llave ``<llavero>/cryptoKeys/tenant-<t>`` (`OG_KMS_KEY_ALIAS` es el
llavero): es lo que aprovisiona Terraform, también para los inquilinos no dedicados. La llave
de la plataforma nunca envuelve ni se programa para destrucción. Del plan dedicado se conserva
la vigencia corta en caché, y un `tier` dedicado fuera de `OG_DEDICATED_KEY_TENANTS` es un
error, igual que una clave vigente envuelta con otra llave: hay que rotarla.

El material se cachea en proceso como máximo `KEY_CACHE_MAX_TTL_SECONDS`, por lo que la
destrucción es efectiva en todas las instancias pasado ese plazo.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from ...config import KEY_CACHE_MAX_TTL_SECONDS, Settings
from ...crypto.envelope import build_aad, escape_component, hkdf_sha256
from ...crypto.material_cache import AtomicMaterialCache, tenant_cache_key, tenant_cache_prefix
from ...domain.tenancy import DEDICATED_TIERS, require_known_tier
from ...domain.value_objects import TenantId
from ...errors import ConcurrencyError, ConfigurationError, DecryptionError, KeyDestroyedError
from ...ports.config_port import ConfigProvider
from ...ports.crypto import KeyProvider
from ..aead import FORMAT, KEY_BYTES, NONCE_BYTES, TenantKey, key_info, require_aesgcm
from ._client import firestore_client, firestore_transactional, kms_client

TOMBSTONE: Final[str] = "DESTROYED"
#: Vigencia máxima en caché para inquilinos del plan dedicado.
DEDICATED_TTL_SECONDS: Final[int] = 60
_MAX_DELETE_ROUNDS: Final[int] = 10
#: versión (4) + nonce + clave de datos + etiqueta (16).
_WRAPPED_BYTES: Final[int] = 4 + NONCE_BYTES + KEY_BYTES + 16
_KEY_RING: Final[re.Pattern[str]] = re.compile(
    r"projects/[^/]+/locations/[^/]+/keyRings/[A-Za-z0-9_-]+"
)
_UNWRAP_FAILED: Final[str] = "no se pudo desenvolver la clave para este tenant"

#: Errores de KMS (por nombre de clase) que significan que la clave guardada no puede abrirse.
_UNWRAP_ERRORS: Final[frozenset[str]] = frozenset(
    {"FailedPrecondition", "InvalidArgument", "NotFound", "PermissionDenied"}
)

#: `CryptoKeyVersionState`, por si la respuesta trae el número en vez del enumerado.
_STATE_NAMES: Final[tuple[str, ...]] = (
    "CRYPTO_KEY_VERSION_STATE_UNSPECIFIED",
    "ENABLED",
    "DISABLED",
    "DESTROYED",
    "DESTROY_SCHEDULED",
    "PENDING_GENERATION",
    "PENDING_IMPORT",
    "IMPORT_FAILED",
    "GENERATION_FAILED",
    "PENDING_EXTERNAL_DESTRUCTION",
    "EXTERNAL_DESTRUCTION_FAILED",
)
#: Estados que hay que destruir. Una versión deshabilitada puede volver a habilitarse.
_DESTROYABLE: Final[frozenset[str]] = frozenset({"ENABLED", "DISABLED"})
#: Estados sin nada más que hacer. Cualquier otro obliga a repetir la destrucción.
_SETTLED: Final[frozenset[str]] = frozenset(
    {
        "DESTROYED",
        "DESTROY_SCHEDULED",
        "GENERATION_FAILED",
        "IMPORT_FAILED",
        "PENDING_EXTERNAL_DESTRUCTION",
    }
)


def _has_class_name(exc: BaseException | None, name: str) -> bool:
    """Compara por nombre, con la causa encadenada, para no importar `google.api_core`."""
    for _ in range(5):
        if exc is None:
            break
        if type(exc).__name__ == name:
            return True
        exc = exc.__cause__
    return False


def _state_name(state: Any) -> str:
    name = getattr(state, "name", None)
    if isinstance(name, str):
        return name
    if isinstance(state, int) and 0 <= state < len(_STATE_NAMES):
        return _STATE_NAMES[state]
    return str(state)


def _doc_id(version: int) -> str:
    return f"{version:010d}"


def _version_of(item: Mapping[str, Any]) -> int:
    return int(item["version"])


def _kms_aad(tenant_id: TenantId) -> bytes:
    return f"tenant={escape_component(tenant_id.value)}|purpose=branch-key".encode()


class FirestoreKeyProvider(KeyProvider):
    """Proveedor de claves de Google: KMS protege una clave versionada por inquilino."""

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

    def _cached(
        self, tenant_id: TenantId, label: str, loader: Callable[[], TenantKey]
    ) -> TenantKey:
        ttl = min(self._settings.key_cache_ttl_seconds, KEY_CACHE_MAX_TTL_SECONDS)
        if self._is_dedicated(tenant_id):
            ttl = min(ttl, DEDICATED_TTL_SECONDS)

        def load() -> bytes:
            key = loader()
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
        # Una sola consulta: la lápida y las versiones se ven a la vez.
        items = self._live_items(tenant_id)
        item = next((i for i in items if _version_of(i) == version), None)
        if item is None:
            raise DecryptionError(_UNWRAP_FAILED, tenant_id=tenant_id.value)
        # Las versiones anteriores solo se leen si la vigente ya corresponde al plan.
        self._checked_current(tenant_id, items)
        return self._open(tenant_id, item)

    def _checked_current(
        self, tenant_id: TenantId, items: list[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        """Versión vigente, siempre que la envuelva la llave que corresponde hoy."""
        newest = max(items, key=_version_of)
        if newest["kms_key_name"] != self._plan_key(tenant_id):
            raise ConfigurationError(
                "la clave vigente del inquilino no está envuelta con su llave de KMS: rótela",
                tenant_id=tenant_id.value,
            )
        return newest

    def _open(self, tenant_id: TenantId, item: Mapping[str, Any]) -> TenantKey:
        client = kms_client()
        try:
            response = client.decrypt(
                request={
                    "name": str(item["kms_key_name"]),
                    "ciphertext": bytes(item["wrapped_key"]),
                    "additional_authenticated_data": _kms_aad(tenant_id),
                }
            )
        except Exception as exc:
            if type(exc).__name__ not in _UNWRAP_ERRORS:
                raise
            # Sin encadenar: la respuesta de KMS no debe viajar en la excepción.
            raise DecryptionError(_UNWRAP_FAILED, tenant_id=tenant_id.value) from None
        return TenantKey(_version_of(item), bytes(response.plaintext))

    def _create(self, tenant_id: TenantId, version: int) -> TenantKey | None:
        """Crea una versión si no hay lápida ni otra igual. `None` si no se pudo."""
        key_name = self._plan_key(tenant_id)
        material = secrets.token_bytes(KEY_BYTES)
        client = kms_client()
        try:
            response = client.encrypt(
                request={
                    "name": key_name,
                    "plaintext": material,
                    "additional_authenticated_data": _kms_aad(tenant_id),
                }
            )
        except Exception as exc:
            if type(exc).__name__ != "NotFound":
                raise
            raise ConfigurationError(
                "no existe la llave de KMS del inquilino: la aprovisiona Terraform",
                tenant_id=tenant_id.value,
            ) from None
        document = {
            "version": version,
            "wrapped_key": bytes(response.ciphertext),
            "kms_key_name": key_name,
            "created_at": datetime.now(UTC).isoformat(),
        }
        keys = self._keys(tenant_id)
        tombstone = keys.document(TOMBSTONE)
        target = keys.document(_doc_id(version))
        written = False

        def run(tx: Any) -> None:
            # Sin efectos externos: el SDK puede reejecutar esta función.
            nonlocal written
            written = False
            if tombstone.get(transaction=tx).exists or target.get(transaction=tx).exists:
                return
            tx.create(target, document)
            written = True

        db = self._db()
        try:
            firestore_transactional(run)(db.transaction())
        except Exception as exc:
            if _has_class_name(exc, "AlreadyExists") or _has_class_name(exc, "Aborted"):
                return None
            raise
        return TenantKey(version, material) if written else None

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
            raise DecryptionError(_UNWRAP_FAILED, tenant_id=tenant_id.value)
        version = int.from_bytes(wrapped_key[:4], "big")
        key = self.key_for_version(tenant_id, version)
        try:
            plaintext: bytes = aesgcm(self._wrapping_key(tenant_id, key, purpose)).decrypt(
                wrapped_key[4 : 4 + NONCE_BYTES],
                wrapped_key[4 + NONCE_BYTES :],
                self._wrapping_aad(tenant_id, version, purpose),
            )
        except InvalidTag:
            raise DecryptionError(_UNWRAP_FAILED, tenant_id=tenant_id.value) from None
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
        keys = self._keys(tenant_id)
        # 1. La lápida primero: desde aquí nadie crea claves para este inquilino.
        try:
            keys.document(TOMBSTONE).create({"created_at": datetime.now(UTC).isoformat()})
        except Exception as exc:
            if not _has_class_name(exc, "AlreadyExists"):
                raise
        # 2. Borrar las versiones y releer hasta que no quede ninguna.
        for _ in range(_MAX_DELETE_ROUNDS):
            versions = [s.id for s in keys.stream() if s.id != TOMBSTONE]
            if not versions:
                break
            for doc_id in versions:
                keys.document(doc_id).delete()
        else:
            raise ConcurrencyError("quedan versiones de clave sin borrar: repita la destrucción")
        self._invalidate(tenant_id)
        # 3. Programar la destrucción en KMS.
        self._destroy_kms_versions(tenant_id)
        return True

    def is_shredded(self, tenant_id: TenantId) -> bool:
        """Irrecuperable por lápida y claves borradas.

        No mira Cloud KMS: responde que sí aunque su destrucción haya fallado. Esa parte se
        completa repitiendo `shred_tenant_key`.
        """
        return bool(self._keys(tenant_id).document(TOMBSTONE).get().exists)

    # -- Interno -----------------------------------------------------------

    def _destroy_kms_versions(self, tenant_id: TenantId) -> None:
        client = kms_client()
        pending = False
        for version in client.list_crypto_key_versions(
            request={"parent": self._key_name(tenant_id)}
        ):
            state = _state_name(version.state)
            if state in _DESTROYABLE:
                try:
                    client.destroy_crypto_key_version(request={"name": version.name})
                except Exception as exc:
                    if type(exc).__name__ != "FailedPrecondition":
                        raise
                    # Otra destrucción pudo adelantarse.
                    current = client.get_crypto_key_version(request={"name": version.name})
                    if _state_name(current.state) not in _SETTLED:
                        raise
            elif state not in _SETTLED:
                pending = True
        if pending:
            raise ConcurrencyError(
                "quedan versiones de KMS sin destruir: repita la destrucción",
                tenant_id=tenant_id.value,
            )

    def _is_dedicated(self, tenant_id: TenantId) -> bool:
        return tenant_id.value in self._settings.dedicated_key_tenants

    def _key_name(self, tenant_id: TenantId) -> str:
        ring = self._settings.kms_key_alias
        if not _KEY_RING.fullmatch(ring):
            raise ConfigurationError(
                "falta OG_KMS_KEY_ALIAS con el llavero de Cloud KMS",
                variable="OG_KMS_KEY_ALIAS",
            )
        return f"{ring}/cryptoKeys/tenant-{tenant_id.value}"

    def _plan_key(self, tenant_id: TenantId) -> str:
        """Llave de KMS del inquilino, con su plan actual validado."""
        config = self._config.get_tenant_config(tenant_id)
        require_known_tier(tenant_id, config)
        tier = config.get("tier")
        if not self._is_dedicated(tenant_id) and str(tier or "").lower() in DEDICATED_TIERS:
            raise ConfigurationError(
                "el inquilino es de plan dedicado y falta en OG_DEDICATED_KEY_TENANTS",
                tenant_id=tenant_id.value,
                variable="OG_DEDICATED_KEY_TENANTS",
            )
        return self._key_name(tenant_id)

    def _db(self) -> Any:
        return firestore_client(self._settings.gcp_project, self._settings.firestore_database)

    def _keys(self, tenant_id: TenantId) -> Any:
        return self._db().collection("tenants").document(tenant_id.value).collection("keys")

    def _live_items(self, tenant_id: TenantId) -> list[Mapping[str, Any]]:
        """Versiones existentes; con lápida, `KeyDestroyedError`."""
        snapshots = list(self._keys(tenant_id).stream())
        if any(s.id == TOMBSTONE for s in snapshots):
            raise KeyDestroyedError(
                "el material de clave del tenant fue destruido", tenant_id=tenant_id.value
            )
        return [s.to_dict() for s in snapshots]

    def _invalidate(self, tenant_id: TenantId) -> None:
        self._cache.invalidate_prefix(tenant_cache_prefix(tenant_id.value))

    def _wrapping_key(self, tenant_id: TenantId, key: TenantKey, purpose: str) -> bytes:
        info = key_info(tenant_id, "wrap", key.version, purpose)
        return hkdf_sha256(key.material, info=info, length=KEY_BYTES)

    @staticmethod
    def _wrapping_aad(tenant_id: TenantId, version: int, purpose: str) -> bytes:
        context = {"key_version": str(version), "purpose": purpose}
        return build_aad(tenant_id, context=context, version=FORMAT)


__all__ = ["FirestoreKeyProvider"]
