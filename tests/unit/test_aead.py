"""Cifrado de campos AES-256-GCM: vectores, ida y vuelta y detección de alteraciones."""

from __future__ import annotations

import base64
import copy
import io
import json
import logging
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from onboarding_generico.adapters.aead import AesGcmFieldCipher, TenantKey, require_aesgcm
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import DecryptionError, ValidationError
from onboarding_generico.observability import configure_logging

TENANT = TenantId("acme")
OTHER = TenantId("otro")
ITEM: dict[str, Any] = {
    "id_number": "D23145890",
    "raw_text": "línea ñ",
    "claims": {"a": [1, 2.5, None, True]},
    "face_embedding": b"\x00\x01",
    "email": None,
    "phone": 59170000000,
    "version": 1,
    "state": "CREATED",
    "tier": None,
    "cache_hint": "volátil",
}


class _Keys:
    """Fuente de claves mínima, con versiones por inquilino."""

    def __init__(self) -> None:
        self.versions = 1

    def current_key(self, tenant_id: TenantId) -> TenantKey:
        return self.key_for_version(tenant_id, self.versions)

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
        # Dos inquilinos con el mismo material: el aislamiento debe venir del AAD y del HKDF.
        return TenantKey(version, bytes([version]) * 32)

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        return b"d" * length


@pytest.fixture()
def keys() -> _Keys:
    return _Keys()


@pytest.fixture()
def cipher(keys: _Keys) -> AesGcmFieldCipher:
    return AesGcmFieldCipher(keys)


def _as_stored(value: Any) -> Any:
    """Como lo devuelve el recurso de DynamoDB: los números son `Decimal`."""
    if isinstance(value, dict):
        return {k: _as_stored(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_as_stored(v) for v in value]
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    return value


def test_aes_256_gcm_known_vector() -> None:
    sealed = require_aesgcm()(bytes(32)).encrypt(bytes(12), bytes(16), None)
    assert sealed.hex() == ("cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")


def test_round_trip_of_every_type_also_after_decimal(cipher: AesGcmFieldCipher) -> None:
    encrypted = cipher.encrypt_item(TENANT, ITEM, record_id="s-1")
    assert "D23145890" not in str(encrypted)
    assert encrypted["state"] == "CREATED" and "__og_env__id_number" in encrypted
    assert all(isinstance(v, str) for v in encrypted["__og_meta"].values())
    for stored in (encrypted, _as_stored(encrypted)):
        assert cipher.decrypt_item(TENANT, stored, record_id="s-1") == ITEM


def test_record_id_is_mandatory(cipher: AesGcmFieldCipher) -> None:
    for record_id in (None, ""):
        with pytest.raises(ValidationError):
            cipher.encrypt_item(TENANT, ITEM, record_id=record_id)
        with pytest.raises(ValidationError):
            cipher.decrypt_item(TENANT, {}, record_id=record_id)


@pytest.mark.parametrize(
    "item",
    [{"__og_meta": 1}, {"state": 1.5}, {"state": Decimal("1.5")}, {f"f{i}": 1 for i in range(257)}],
)
def test_invalid_input_is_rejected(cipher: AesGcmFieldCipher, item: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        cipher.encrypt_item(TENANT, item, record_id="s-1")


def test_another_tenant_or_another_record_fails(cipher: AesGcmFieldCipher) -> None:
    encrypted = cipher.encrypt_item(TENANT, ITEM, record_id="s-1")
    with pytest.raises(DecryptionError):
        cipher.decrypt_item(OTHER, encrypted, record_id="s-1")
    with pytest.raises(DecryptionError):
        cipher.decrypt_item(TENANT, encrypted, record_id="s-2")


def _flip(text: str) -> str:
    raw = bytearray(base64.b64decode(text))
    raw[0] ^= 1
    return base64.b64encode(bytes(raw)).decode()


def _tamper(item: dict[str, Any], what: str) -> None:
    env, meta = item["__og_env__id_number"], item["__og_meta"]
    if what == "formato":
        meta["format"] = "og-aead-v2"
    elif what == "version":
        meta["key_version"] = "2"
    elif what == "sal":
        meta["salt"] = _flip(meta["salt"])
    elif what == "nonce":
        env["n"] = _flip(env["n"])
    elif what == "cifrado":
        env["c"] = _flip(env["c"])
    elif what == "etiqueta":
        raw = bytearray(base64.b64decode(env["c"]))
        raw[-1] ^= 1
        env["c"] = base64.b64encode(bytes(raw)).decode()
    elif what == "firma":
        item["__og_signature"] = "0" * 64
    elif what == "sin firma":
        del item["__og_signature"]
    elif what == "campo en claro":
        item["state"] = "DECIDED"
    elif what == "campo agregado":
        item["country"] = "BO"
    elif what == "campo quitado":
        del item["__og_env__raw_text"]
    elif what == "campos intercambiados":
        item["__og_env__id_number"], item["__og_env__raw_text"] = (
            item["__og_env__raw_text"],
            env,
        )
    elif what == "float inyectado":
        item["state"] = 1.5


@pytest.mark.parametrize(
    "what",
    [
        "formato",
        "version",
        "sal",
        "nonce",
        "cifrado",
        "etiqueta",
        "firma",
        "sin firma",
        "campo en claro",
        "campo agregado",
        "campo quitado",
        "campos intercambiados",
        "float inyectado",
    ],
)
def test_any_alteration_fails(cipher: AesGcmFieldCipher, what: str) -> None:
    encrypted = copy.deepcopy(cipher.encrypt_item(TENANT, ITEM, record_id="s-1"))
    _tamper(encrypted, what)
    with pytest.raises(DecryptionError):
        cipher.decrypt_item(TENANT, encrypted, record_id="s-1")


def test_unprotected_fields_can_change(cipher: AesGcmFieldCipher) -> None:
    encrypted = cipher.encrypt_item(TENANT, ITEM, record_id="s-1")
    encrypted["cache_hint"] = "otro"
    assert cipher.decrypt_item(TENANT, encrypted, record_id="s-1")["cache_hint"] == "otro"


def test_nonces_and_salts_are_unique(cipher: AesGcmFieldCipher) -> None:
    nonces, salts = set(), set()
    for _ in range(10_000):
        encrypted = cipher.encrypt_item(TENANT, {"id_number": "x"}, record_id="s")
        nonces.add(encrypted["__og_env__id_number"]["n"])
        salts.add(encrypted["__og_meta"]["salt"])
    assert len(nonces) == len(salts) == 10_000


def test_beacon_keeps_128_bits(cipher: AesGcmFieldCipher) -> None:
    """Longitud fijada por el ADR-0026: cambiarla exige un ADR nuevo."""
    owner, digest = cipher.beacon(TENANT, "id_number", "D23145890").split("#")
    assert owner == TENANT.value
    assert len(bytes.fromhex(digest)) * 8 == 128


@pytest.mark.parametrize(
    ("field_name", "value", "expected"),
    [
        # El valor incluye `=`, `|` y `%` a propósito: el valor no se escapa; el nombre sí.
        ("id_number", "a=b|c%d", "acme#65e2743531ac985f985e08d53cabd07b"),
        ("a=b", "c", "acme#5e86dcdb5fe76bc5c44203c523585b53"),
    ],
)
def test_beacon_bytes_do_not_change(
    cipher: AesGcmFieldCipher, field_name: str, value: str, expected: str
) -> None:
    assert cipher.beacon(TENANT, field_name, value) == expected


def test_reading_after_rotation_and_stable_index(cipher: AesGcmFieldCipher, keys: _Keys) -> None:
    before = cipher.encrypt_item(TENANT, ITEM, record_id="s-1")
    index = cipher.beacon(TENANT, "id_number", "D23145890")
    keys.versions = 2
    assert cipher.encrypt_item(TENANT, ITEM, record_id="s-1")["__og_meta"]["key_version"] == "2"
    assert cipher.decrypt_item(TENANT, before, record_id="s-1") == ITEM
    assert cipher.beacon(TENANT, "id_number", "D23145890") == index
    assert index.startswith("acme#")


def test_cryptography_is_only_imported_lazily_inside_adapters() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "onboarding_generico"
    for source in root.rglob("*.py"):
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith(("from cryptography", "import cryptography")):
                assert "adapters" in source.parts, source
                assert line.startswith(" "), f"importación a nivel de módulo en {source}"


def test_key_material_is_not_in_repr() -> None:
    assert "material" not in repr(TenantKey(1, b"\x07" * 32))
    assert "x07" not in repr(TenantKey(1, b"\x07" * 32))


@pytest.mark.parametrize(
    "value",
    [Decimal("1"), ("a",), {1: "a"}, [b"x"], {"k": b"x"}, {"k": [Decimal("2")]}, {"a", "b"}],
)
def test_values_that_would_change_type_are_not_encrypted(
    cipher: AesGcmFieldCipher, value: Any
) -> None:
    with pytest.raises(ValidationError):
        cipher.encrypt_item(TENANT, {"id_number": value}, record_id="s-1")


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("key_version", "9" * 5000),
        ("key_version", "99999999999999999999"),
        ("key_version", 1),
        ("salt", "\ud800"),
        ("salt", 5),
        ("extra", "\ud800"),
        ("extra", b"x"),
        ("extra", object()),
        ("__og_signature", "\ud800"),
        ("state", "\ud800"),
        (7, "x"),
    ],
)
def test_hostile_metadata_is_a_decryption_error(
    cipher: AesGcmFieldCipher, where: Any, value: Any
) -> None:
    stored = cipher.encrypt_item(TENANT, {"id_number": "1", "state": "x"}, record_id="s-1")
    if where in ("key_version", "salt", "extra"):
        stored["__og_meta"] = {**stored["__og_meta"], where: value}
    else:
        stored[where] = value
    with pytest.raises(DecryptionError):
        cipher.decrypt_item(TENANT, stored, record_id="s-1")


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


class _BrokenKeys(_Keys):
    """La clave del inquilino no puede abrirse."""

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
        raise DecryptionError("no se pudo desenvolver la clave para este tenant")

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        raise DecryptionError("no se pudo desenvolver la clave para este tenant")


@pytest.mark.parametrize(
    "case", ["alteracion", "otro_inquilino", "clave_al_descifrar", "clave_al_cifrar", "beacon"]
)
def test_a_decryption_failure_leaves_the_signal_and_propagates(
    cipher: AesGcmFieldCipher, log: io.StringIO, case: str
) -> None:
    stored = cipher.encrypt_item(TENANT, ITEM, record_id="s-1")
    broken = AesGcmFieldCipher(_BrokenKeys())
    requested = OTHER if case == "otro_inquilino" else TENANT

    with pytest.raises(DecryptionError):
        if case == "alteracion":
            cipher.decrypt_item(TENANT, {**stored, "state": "PURGED"}, record_id="s-1")
        elif case == "otro_inquilino":
            cipher.decrypt_item(OTHER, stored, record_id="s-1")
        elif case == "clave_al_descifrar":
            broken.decrypt_item(TENANT, stored, record_id="s-1")
        elif case == "clave_al_cifrar":
            broken.encrypt_item(TENANT, ITEM, record_id="s-1")
        else:
            broken.beacon(TENANT, "id_number", "D23145890")

    (record,) = [json.loads(line) for line in log.getvalue().splitlines()]
    assert record["severity"] == "WARNING" and record["tenant_id"] == requested.value
    assert record["fields"]["event"] == "decryption_failed"
    assert "D23145890" not in log.getvalue()


def test_the_signal_never_carries_the_error_details(log: io.StringIO) -> None:
    class _DetailedKeys(_Keys):
        def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
            raise DecryptionError("texto fijo", missing="valor-centinela")

    with pytest.raises(DecryptionError):
        AesGcmFieldCipher(_DetailedKeys()).encrypt_item(TENANT, ITEM, record_id="s-1")

    assert "texto fijo" in log.getvalue() and "valor-centinela" not in log.getvalue()
