"""Almacén de objetos en memoria.

Reproduce el comportamiento relevante de S3 y GCS:

- La clave se prefija con el tenant, de modo que un llamador **no puede**
  escribir ni leer en el espacio de otro tenant aunque construya la clave a
  mano: el prefijo se antepone en el adaptador, no lo aporta el llamador.
- `get` verifica el sha256 declarado antes de devolver los bytes
  (invariante I6): sustituir el objeto tras el registro produce
  `IntegrityError`.
- Las URLs prefirmadas son opacas y caducan; aquí se emulan con un token
  firmado en memoria, suficiente para probar el flujo de carga directa.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ...domain.enums import ArtifactSlot
from ...domain.value_objects import ObjectRef, SessionId, TenantId
from ...errors import (
    AuthorizationError,
    ConcurrencyError,
    IntegrityError,
    ObjectNotFoundError,
    TenantIsolationError,
    ValidationError,
)
from ...observability import tenant_scope_error
from ...ports.object_storage import ObjectStorage, PresignedUpload

SCHEME: str = "mem"


@dataclass(slots=True)
class _StoredObject:
    data: bytes
    content_type: str
    metadata: dict[str, str]
    sha256: str
    #: Marca vacía de una clave de subida sellada: no es un artefacto.
    sealed: bool = False


class InMemoryObjectStorage(ObjectStorage):
    """Almacén de objetos con prefijo obligatorio por tenant."""

    __slots__ = ("_clock", "_lock", "_max_bytes", "_objects", "_presigned", "bucket")

    def __init__(
        self,
        bucket: str = "og-dev-artifacts",
        clock: Any = None,
        max_artifact_bytes: int = 12_000_000,
    ) -> None:
        self.bucket = bucket
        self._max_bytes = max_artifact_bytes
        self._objects: dict[str, _StoredObject] = {}
        self._presigned: dict[str, tuple[str, float, str]] = {}
        self._lock = threading.RLock()
        self._clock = clock or time.monotonic

    # -- Auxiliares -------------------------------------------------------

    @staticmethod
    def _scoped_key(tenant_id: TenantId, key: str) -> str:
        """Prefija con el tenant y rechaza escapes de ruta."""
        cleaned = key.lstrip("/")
        if ".." in cleaned.split("/"):
            raise tenant_scope_error(
                "la clave contiene un salto de directorio", tenant_id=tenant_id.value
            )
        prefix = f"tenants/{tenant_id.value}/"
        if cleaned.startswith(prefix):
            return cleaned
        return prefix + cleaned

    def _assert_in_scope(self, tenant_id: TenantId, ref: ObjectRef) -> str:
        prefix = f"tenants/{tenant_id.value}/"
        if not ref.key.startswith(prefix):
            # Es la detección temprana; el cifrado con AAD es la red de abajo.
            raise tenant_scope_error(
                "la referencia apunta fuera del alcance del tenant",
                tenant_id=tenant_id.value,
            )
        if ref.bucket != self.bucket:
            raise tenant_scope_error(
                "la referencia apunta a otro bucket", tenant_id=tenant_id.value, bucket=ref.bucket
            )
        return ref.key

    # -- API del puerto ---------------------------------------------------

    def put(
        self,
        tenant_id: TenantId,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectRef:
        scoped = self._scoped_key(tenant_id, key)
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            self._objects[scoped] = _StoredObject(
                data=bytes(data),
                content_type=content_type,
                metadata=dict(metadata or {}),
                sha256=digest,
            )
        return ObjectRef.build(
            scheme=SCHEME,
            bucket=self.bucket,
            key=scoped,
            sha256=digest,
            size_bytes=len(data),
            content_type=content_type,
        )

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        scoped = self._assert_in_scope(tenant_id, ref)
        with self._lock:
            stored = self._objects.get(scoped)
        if stored is None or stored.sealed:
            raise ObjectNotFoundError("el objeto no existe", key=scoped)
        if len(stored.data) > self._max_bytes:
            raise ValidationError(
                "el objeto supera el tamaño máximo admitido",
                key=scoped,
                max_bytes=self._max_bytes,
            )
        if stored.sha256 != ref.sha256:
            raise IntegrityError(
                "el sha256 del objeto no coincide con el declarado (invariante I6)",
                key=scoped,
                expected=ref.sha256,
                actual=stored.sha256,
            )
        return stored.data

    def exists(self, tenant_id: TenantId, ref: ObjectRef) -> bool:
        try:
            scoped = self._assert_in_scope(tenant_id, ref)
        except TenantIsolationError:
            return False
        with self._lock:
            stored = self._objects.get(scoped)
        return stored is not None and not stored.sealed

    def presign_put(
        self,
        tenant_id: TenantId,
        key: str,
        *,
        ttl_seconds: int = 900,
        content_type: str = "application/octet-stream",
        max_bytes: int | None = None,
    ) -> PresignedUpload:
        scoped = self._scoped_key(tenant_id, key)
        token = hashlib.sha256(f"put:{scoped}:{self._clock()}:{ttl_seconds}".encode()).hexdigest()[
            :32
        ]
        with self._lock:
            self._presigned[token] = (scoped, self._clock() + ttl_seconds, "PUT")
        limit = f"&max_bytes={max_bytes}" if max_bytes else ""
        url = f"{SCHEME}://{self.bucket}/{scoped}?token={token}&op=put&ct={content_type}{limit}"
        return PresignedUpload(url)

    def presign_get(self, tenant_id: TenantId, ref: ObjectRef, *, ttl_seconds: int = 900) -> str:
        scoped = self._assert_in_scope(tenant_id, ref)
        token = hashlib.sha256(f"get:{scoped}:{self._clock()}:{ttl_seconds}".encode()).hexdigest()[
            :32
        ]
        with self._lock:
            self._presigned[token] = (scoped, self._clock() + ttl_seconds, "GET")
        return f"{SCHEME}://{self.bucket}/{scoped}?token={token}&op=get"

    def delete_many(self, tenant_id: TenantId, refs: Sequence[ObjectRef]) -> int:
        deleted = 0
        for ref in refs:
            try:
                scoped = self._assert_in_scope(tenant_id, ref)
            except TenantIsolationError:
                continue
            with self._lock:
                if self._objects.pop(scoped, None) is not None:
                    deleted += 1
        return deleted

    def delete_prefix(self, tenant_id: TenantId, prefix: str) -> int:
        scoped_prefix = self._scoped_key(tenant_id, prefix)
        # El prefijo es un directorio, como en S3 y GCS: `a/b` no alcanza a `a/bc`.
        if not scoped_prefix.endswith("/"):
            scoped_prefix += "/"
        with self._lock:
            targets = [k for k in self._objects if k.startswith(scoped_prefix)]
            # Las marcas de sellado se borran pero no se cuentan.
            removed = [self._objects.pop(key) for key in targets]
        return sum(1 for stored in removed if not stored.sealed)

    def delete_session_slot(
        self, tenant_id: TenantId, session_id: SessionId, slot: ArtifactSlot
    ) -> int:
        base = self._scoped_key(tenant_id, f"sessions/{session_id.value}/{slot}")
        with self._lock:
            targets = [k for k in self._objects if k == base or k.startswith(f"{base}-")]
            removed = [self._objects.pop(key) for key in targets]
        return sum(1 for stored in removed if not stored.sealed)

    def seal_upload(self, tenant_id: TenantId, key: str) -> None:
        scoped = self._scoped_key(tenant_id, key)
        with self._lock:
            # Sin versiones: la marca reemplaza el contenido y otro sellado deja otra marca.
            self._objects[scoped] = _StoredObject(
                data=b"",
                content_type="application/octet-stream",
                metadata={},
                sha256=hashlib.sha256(b"").hexdigest(),
                sealed=True,
            )

    # -- Utilidades de prueba ---------------------------------------------

    def upload_presigned(self, url: str, data: bytes) -> None:
        """Carga de cliente con una URL prefirmada: una sola escritura por clave."""
        key = self.resolve_presigned(url)
        if key is None or "&op=put" not in url:
            raise AuthorizationError("la URL prefirmada de carga no es válida o venció")
        with self._lock:
            if key in self._objects:
                raise ConcurrencyError("ya existe un objeto en esa clave", key=key)
            self._objects[key] = _StoredObject(
                data=bytes(data),
                content_type=url.split("&ct=", 1)[1].split("&", 1)[0],
                metadata={},
                sha256=hashlib.sha256(data).hexdigest(),
            )

    def resolve_presigned(self, url: str) -> str | None:
        """Valida una URL prefirmada emulada y devuelve la clave, o `None`."""
        if "token=" not in url:
            return None
        token = url.split("token=", 1)[1].split("&", 1)[0]
        with self._lock:
            entry = self._presigned.get(token)
        if entry is None or entry[1] <= self._clock():
            return None
        return entry[0]

    def object_count(self, tenant_id: TenantId | None = None) -> int:
        """Objetos con contenido; las marcas de sellado no cuentan."""
        prefix = "" if tenant_id is None else f"tenants/{tenant_id.value}/"
        with self._lock:
            return sum(1 for k, v in self._objects.items() if k.startswith(prefix) and not v.sealed)


__all__ = ["InMemoryObjectStorage"]
