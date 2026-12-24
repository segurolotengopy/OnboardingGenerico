"""Cifrado de campos con AES-256-GCM y clave por inquilino (ADR-0019).

Jerarquía: clave de inquilino versionada → clave por registro (HKDF-SHA256 con sal aleatoria de
32 bytes) → AES-256-GCM con un nonce aleatorio por campo. El registro entero va firmado con
HMAC-SHA256. Las primitivas de cifrado son de la biblioteca `cryptography`; de dónde sale la
clave de inquilino lo decide cada nube (`TenantKeySource`).

`tenant_id` es Associated Data de cada campo y de la firma: leído con otro inquilino, falla.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, Protocol

from ..crypto.envelope import _from_bytes, _to_bytes, build_aad, escape_component, hkdf_sha256
from ..crypto.field_policy import CryptoAction, FieldPolicy, default_policy
from ..domain.value_objects import TenantId
from ..errors import DecryptionError, MissingDependencyError, ValidationError
from ..observability import EVENT_DECRYPTION_FAILED, report_security_event
from ..ports.crypto import FieldCipher

FORMAT: Final[str] = "og-aead-v1"
ENVELOPE_PREFIX: Final[str] = "__og_env__"
META_FIELD: Final[str] = "__og_meta"
SIGNATURE_FIELD: Final[str] = "__og_signature"
RESERVED: Final[str] = "__og_"

KEY_BYTES: Final[int] = 32
NONCE_BYTES: Final[int] = 12
SALT_BYTES: Final[int] = 32
#: Una versión de clave más larga que esto no la emite ningún proveedor.
_MAX_VERSION_DIGITS: Final[int] = 10
MAX_FIELDS: Final[int] = 256
_PURPOSE: Final[str] = "ekyc-record"


def require_aesgcm() -> Any:
    """Importa `AESGCM` o lanza `MissingDependencyError` con el extra a instalar."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("cryptography", "aws o gcp") from exc
    return AESGCM


@dataclass(frozen=True, slots=True)
class TenantKey:
    """Una versión de la clave de un inquilino. El material nunca aparece en `repr`."""

    version: int
    material: bytes = field(repr=False)


class TenantKeySource(Protocol):
    """Lo que el cifrador necesita de un proveedor de claves por inquilino."""

    def current_key(self, tenant_id: TenantId) -> TenantKey: ...

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey: ...

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes: ...


def key_info(tenant_id: TenantId, usage: str, version: int, purpose: str | None = None) -> bytes:
    """Cadena `info` de HKDF; escapa cada componente para que sea inyectiva."""
    info = (
        f"og-kdf-v1|tenant={escape_component(tenant_id.value)}"
        f"|usage={escape_component(usage)}|v={version}"
    )
    if purpose is not None:
        info += f"|purpose={escape_component(purpose)}"
    return info.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(data: Any) -> bytes:
    if not isinstance(data, str):
        raise DecryptionError("campo base64 inválido")
    try:
        return base64.b64decode(data.encode("ascii"), validate=True)
    except ValueError as exc:
        raise DecryptionError("campo base64 inválido") from exc


def _plain(value: Any) -> Any:
    """Valor en claro tal como sobrevive al almacén: `Decimal` entero vuelve a ser `int`."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    if isinstance(value, Mapping) and all(isinstance(k, str) for k in value):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    raise ValidationError(
        "tipo no admitido en un atributo en claro (los `float` no se admiten)",
        type=type(value).__name__,
    )


def _require_stable(value: Any, *, top: bool = True) -> None:
    """Rechaza, antes de cifrar, lo que al descifrar volvería con otro tipo."""
    if (
        value is None
        or isinstance(value, (bool, int, float, str))
        or (top and type(value) is bytes)
    ):
        return
    if isinstance(value, list):
        for element in value:
            _require_stable(element, top=False)
        return
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for element in value.values():
            _require_stable(element, top=False)
        return
    raise ValidationError("tipo no admitido en un atributo cifrado", type=type(value).__name__)


@contextmanager
def _reporting_failures(tenant_id: TenantId) -> Iterator[None]:
    """Deja la señal de todo fallo de descifrado; `KeyDestroyedError` no lo es."""
    try:
        yield
    except DecryptionError as exc:
        # `exc.message` es siempre un texto fijo de este paquete.
        report_security_event(
            EVENT_DECRYPTION_FAILED, tenant_id=tenant_id.value, detail=exc.message
        )
        raise


class AesGcmFieldCipher(FieldCipher):
    """Cifra por atributo según la política y firma el registro completo."""

    __slots__ = ("_keys", "_policy")

    def __init__(self, keys: TenantKeySource, policy: FieldPolicy | None = None) -> None:
        self._keys = keys
        self._policy = policy or default_policy()

    def encrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        with _reporting_failures(tenant_id):
            return self._encrypt_item(tenant_id, item, record_id=record_id)

    def decrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        with _reporting_failures(tenant_id):
            return self._decrypt_item(tenant_id, item, record_id=record_id)

    def beacon(self, tenant_id: TenantId, field_name: str, value: str) -> str:
        """Mismo algoritmo que `EnvelopeFieldCipher.beacon`."""
        with _reporting_failures(tenant_id):
            return self._beacon(tenant_id, field_name, value)

    def _encrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        record = _require_record(record_id)
        if len(item) > MAX_FIELDS:
            raise ValidationError("demasiados campos en un registro", max_fields=MAX_FIELDS)
        if any(name.startswith(RESERVED) for name in item):
            raise ValidationError(f"el prefijo {RESERVED} está reservado", field="item")
        aesgcm = require_aesgcm()
        key = self._keys.current_key(tenant_id)
        salt = secrets.token_bytes(SALT_BYTES)
        cipher = aesgcm(_record_key(tenant_id, key, salt, "record-enc"))
        body: dict[str, Any] = {}
        for name, value in item.items():
            if self._policy.action_for(name) is CryptoAction.ENCRYPT_AND_SIGN and value is not None:
                _require_stable(value)
                nonce = secrets.token_bytes(NONCE_BYTES)
                aad = _aad(tenant_id, key.version, record, name)
                sealed = cipher.encrypt(nonce, _to_bytes(value), aad)
                body[ENVELOPE_PREFIX + name] = {"n": _b64(nonce), "c": _b64(sealed)}
            else:
                body[name] = _plain(value)
        body[META_FIELD] = {"format": FORMAT, "key_version": str(key.version), "salt": _b64(salt)}
        body[SIGNATURE_FIELD] = self._sign(tenant_id, key, salt, record, body)
        return body

    def _decrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        record = _require_record(record_id)
        aesgcm = require_aesgcm()
        from cryptography.exceptions import InvalidTag

        signature = item.get(SIGNATURE_FIELD)
        meta = item.get(META_FIELD)
        if (
            not isinstance(signature, str)
            or not isinstance(meta, Mapping)
            or not all(isinstance(name, str) for name in item)
        ):
            raise DecryptionError("el registro no lleva firma y metadatos")
        version_text = meta.get("key_version")
        if (
            meta.get("format") != FORMAT
            or not isinstance(version_text, str)
            or not (version_text.isascii() and version_text.isdigit())
            or len(version_text) > _MAX_VERSION_DIGITS
        ):
            raise DecryptionError("formato de registro no soportado")
        salt = _unb64(meta.get("salt"))
        if len(salt) != SALT_BYTES:
            raise DecryptionError("sal de registro inválida")
        key = self._keys.key_for_version(tenant_id, int(version_text))
        body = {k: v for k, v in item.items() if k != SIGNATURE_FIELD}
        # La firma se verifica antes de descifrar nada.
        try:
            expected = self._sign(tenant_id, key, salt, record, body)
        except (ValidationError, TypeError, ValueError) as exc:
            # `ValueError` incluye los sustitutos Unicode sueltos al codificar.
            raise DecryptionError("el registro tiene un valor que no pudo firmarse") from exc
        if not signature.isascii() or not hmac.compare_digest(signature, expected):
            raise DecryptionError("la firma del registro no verifica")

        cipher = aesgcm(_record_key(tenant_id, key, salt, "record-enc"))
        result: dict[str, Any] = {}
        for name, value in body.items():
            if name.startswith(ENVELOPE_PREFIX):
                field_name = name[len(ENVELOPE_PREFIX) :]
                aad = _aad(tenant_id, key.version, record, field_name)
                try:
                    plaintext = cipher.decrypt(_unb64(value["n"]), _unb64(value["c"]), aad)
                except (InvalidTag, KeyError, TypeError, ValueError) as exc:
                    raise DecryptionError("fallo de autenticación de un campo") from exc
                result[field_name] = _from_bytes(plaintext)
            elif name != META_FIELD:
                result[name] = _plain(value)
        return result

    def _beacon(self, tenant_id: TenantId, field_name: str, value: str) -> str:
        key = self._keys.derive_key(tenant_id, purpose="beacon")
        message = f"{escape_component(field_name)}={value}"
        digest = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
        return f"{tenant_id.value}#{digest[:32]}"

    def _sign(
        self,
        tenant_id: TenantId,
        key: TenantKey,
        salt: bytes,
        record_id: str,
        body: Mapping[str, Any],
    ) -> str:
        signed = {
            name: _plain(value)
            for name, value in body.items()
            if name.startswith(RESERVED)
            or self._policy.action_for(name) is not CryptoAction.DO_NOTHING
        }
        payload = json.dumps(signed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        message = _aad(tenant_id, key.version, record_id) + b"\x00" + payload.encode("utf-8")
        signing_key = _record_key(tenant_id, key, salt, "record-sign")
        return hmac.new(signing_key, message, hashlib.sha256).hexdigest()


def _require_record(record_id: str | None) -> str:
    if not record_id:
        raise ValidationError("el cifrado exige el identificador del registro", field="record_id")
    return record_id


def _record_key(tenant_id: TenantId, key: TenantKey, salt: bytes, usage: str) -> bytes:
    info = key_info(tenant_id, usage, key.version)
    return hkdf_sha256(key.material, info=info, length=KEY_BYTES, salt=salt)


def _aad(tenant_id: TenantId, version: int, record_id: str, field_name: str | None = None) -> bytes:
    context = {"key_version": str(version), "purpose": _PURPOSE, "record": record_id}
    if field_name is not None:
        context["field"] = field_name
    return build_aad(tenant_id, context=context, version=FORMAT)


__all__ = ["AesGcmFieldCipher", "TenantKey", "TenantKeySource", "key_info", "require_aesgcm"]
