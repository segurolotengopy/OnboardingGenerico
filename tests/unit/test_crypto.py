"""Pruebas de la capa criptográfica: AAD, política por campo y caché atómica."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from onboarding_generico.crypto.envelope import (
    ENVELOPE_VERSION,
    DeterministicRandom,
    Envelope,
    EnvelopeCipher,
    EnvelopeFieldCipher,
    LocalKeyProvider,
    build_aad,
    escape_component,
    hkdf_sha256,
    shred_tenant_key,
)
from onboarding_generico.crypto.field_policy import (
    ENCRYPTED_FIELDS,
    CryptoAction,
    FieldPolicy,
    apply_policy,
    default_policy,
)
from onboarding_generico.crypto.material_cache import (
    AtomicMaterialCache,
    CachedKeyProvider,
    tenant_cache_key,
    tenant_cache_prefix,
)
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import DecryptionError, KeyDestroyedError, ValidationError


@pytest.fixture()
def keys() -> LocalKeyProvider:
    return LocalKeyProvider(b"root-key-de-prueba-32-bytes-xxxx")


@pytest.fixture()
def cipher(keys: LocalKeyProvider) -> EnvelopeCipher:
    return EnvelopeCipher(keys)


@pytest.fixture()
def field_cipher(keys: LocalKeyProvider, cipher: EnvelopeCipher) -> EnvelopeFieldCipher:
    return EnvelopeFieldCipher(cipher, keys)


# --------------------------------------------------------------------------
# Cifrado de sobre y AAD
# --------------------------------------------------------------------------


def test_roundtrip(cipher: EnvelopeCipher, tenant: TenantId) -> None:
    envelope = cipher.encrypt(tenant, b"datos sensibles")
    assert cipher.decrypt(tenant, envelope) == b"datos sensibles"
    assert envelope.version == ENVELOPE_VERSION


def test_decrypting_with_another_tenant_fails(
    cipher: EnvelopeCipher, tenant: TenantId, other_tenant: TenantId
) -> None:
    """**La prueba central del aislamiento multi-tenant.**

    GCP no puede aplicar aislamiento en el plano de datos, así que un error de
    alcance debe producir un fallo de descifrado, nunca una lectura cruzada.
    """
    envelope = cipher.encrypt(tenant, b"numero de documento")
    with pytest.raises(DecryptionError) as excinfo:
        cipher.decrypt(other_tenant, envelope)
    assert excinfo.value.code == "OG_DECRYPTION_FAILED"


def test_decrypting_with_another_context_fails(cipher: EnvelopeCipher, tenant: TenantId) -> None:
    """El contexto entra en el AAD: mover un valor de campo invalida el sobre."""
    envelope = cipher.encrypt(tenant, b"valor", context={"field": "id_number"})
    assert cipher.decrypt(tenant, envelope, context={"field": "id_number"}) == b"valor"
    with pytest.raises(DecryptionError):
        cipher.decrypt(tenant, envelope, context={"field": "first_name"})


def test_tampered_ciphertext_fails_authentication(cipher: EnvelopeCipher, tenant: TenantId) -> None:
    envelope = cipher.encrypt(tenant, b"valor original")
    tampered = Envelope(
        version=envelope.version,
        wrapped_key=envelope.wrapped_key,
        nonce=envelope.nonce,
        ciphertext="AAAA" + envelope.ciphertext[4:],
        tag=envelope.tag,
    )
    with pytest.raises(DecryptionError):
        cipher.decrypt(tenant, tampered)


def test_malformed_envelope_is_rejected(cipher: EnvelopeCipher, tenant: TenantId) -> None:
    with pytest.raises(DecryptionError):
        cipher.decrypt(tenant, {"version": ENVELOPE_VERSION, "nonce": "x"})


def test_nonce_is_fresh_per_encryption(cipher: EnvelopeCipher, tenant: TenantId) -> None:
    first = cipher.encrypt(tenant, b"mismo texto")
    second = cipher.encrypt(tenant, b"mismo texto")
    assert first.nonce != second.nonce
    assert first.ciphertext != second.ciphertext


def test_aad_starts_with_tenant(tenant: TenantId) -> None:
    aad = build_aad(tenant, context={"field": "id_number"})
    assert aad.startswith(f"{ENVELOPE_VERSION}|tenant={tenant.value}".encode())


def test_aad_exact_bytes_without_reserved_characters() -> None:
    tenant = TenantId("acme")
    assert (
        build_aad(tenant, context={"field": "id_number", "a": "b"})
        == b"og-env-v1|tenant=acme|a=b|field=id_number"
    )
    assert build_aad(tenant) == b"og-env-v1|tenant=acme"


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ({"a": "b|c=d"}, {"a": "b", "c": "d"}),
        ({"a=b": "c"}, {"a": "b=c"}),
        ({"a": "%7C"}, {"a": "|"}),
        ({"a": "b|tenant=x"}, {"a": "b", "tenant": "x"}),
    ],
)
def test_aad_does_not_collide_for_different_contexts(
    left: dict[str, str], right: dict[str, str]
) -> None:
    tenant = TenantId("acme")
    assert build_aad(tenant, context=left) != build_aad(tenant, context=right)


def test_aad_escapes_reserved_characters_in_keys_and_values() -> None:
    aad = build_aad(TenantId("acme"), context={"k=|%": "v"})
    assert aad == b"og-env-v1|tenant=acme|k%3D%7C%25=v"


def test_roundtrip_with_reserved_characters_and_no_cross_decrypt(
    cipher: EnvelopeCipher, tenant: TenantId
) -> None:
    # Antes del escape, ambos contextos se serializaban como `a=b|c=d`.
    envelope = cipher.encrypt(tenant, b"secreto", context={"a": "b|c=d"})
    assert cipher.decrypt(tenant, envelope, context={"a": "b|c=d"}) == b"secreto"
    with pytest.raises(DecryptionError):
        cipher.decrypt(tenant, envelope, context={"a": "b", "c": "d"})


def test_deterministic_random_is_reproducible() -> None:
    left = DeterministicRandom(b"semilla")
    right = DeterministicRandom(b"semilla")
    assert left.token_bytes(16) == right.token_bytes(16)


# --------------------------------------------------------------------------
# Cifrado por campo
# --------------------------------------------------------------------------


def test_encrypt_item_applies_policy(field_cipher: EnvelopeFieldCipher, tenant: TenantId) -> None:
    item = {"tenant_id": "acme", "session_id": "s1", "id_number": "D23145890", "state": "CREATED"}
    encrypted = field_cipher.encrypt_item(tenant, item)

    # SIGN_ONLY viaja en claro; ENCRYPT_AND_SIGN se sustituye por un sobre.
    assert encrypted["tenant_id"] == "acme"
    assert encrypted["state"] == "CREATED"
    assert "id_number" not in encrypted
    assert "__og_env__id_number" in encrypted
    assert "D23145890" not in str(encrypted)
    assert field_cipher.decrypt_item(tenant, encrypted) == item


def test_decrypt_item_with_wrong_tenant_fails(
    field_cipher: EnvelopeFieldCipher, tenant: TenantId, other_tenant: TenantId
) -> None:
    encrypted = field_cipher.encrypt_item(tenant, {"id_number": "D23145890"})
    with pytest.raises(DecryptionError):
        field_cipher.decrypt_item(other_tenant, encrypted)


def test_record_signature_detects_tampering_of_signed_fields(
    field_cipher: EnvelopeFieldCipher, tenant: TenantId
) -> None:
    """Un atributo `SIGN_ONLY` viaja en claro pero no se puede alterar."""
    encrypted = field_cipher.encrypt_item(tenant, {"state": "CREATED", "id_number": "X"})
    encrypted["state"] = "DECIDED"
    with pytest.raises(DecryptionError):
        field_cipher.decrypt_item(tenant, encrypted)


def test_beacon_is_deterministic_and_tenant_scoped(
    field_cipher: EnvelopeFieldCipher, tenant: TenantId, other_tenant: TenantId
) -> None:
    first = field_cipher.beacon(tenant, "email", "a@b.c")
    second = field_cipher.beacon(tenant, "email", "a@b.c")
    other = field_cipher.beacon(other_tenant, "email", "a@b.c")
    assert first == second
    assert first != other
    assert first.startswith(f"{tenant.value}#")
    assert "a@b.c" not in first


def test_beacon_keeps_128_bits(field_cipher: EnvelopeFieldCipher, tenant: TenantId) -> None:
    """Longitud fijada por el ADR-0026: cambiarla exige un ADR nuevo."""
    owner, digest = field_cipher.beacon(tenant, "email", "a@example.com").split("#")
    assert owner == tenant.value
    assert len(bytes.fromhex(digest)) * 8 == 128


def test_beacon_differs_per_field(field_cipher: EnvelopeFieldCipher, tenant: TenantId) -> None:
    assert field_cipher.beacon(tenant, "email", "x") != field_cipher.beacon(tenant, "phone", "x")


# Vectores fijos generados con el código previo a escapar `derive_key` y el
# beacon. Si estos bytes cambian, los datos y los índices ya guardados dejan de
# poder leerse: no se ajustan, se corrige el código.
_ROOT = b"RAIZ-DE-PRUEBA-NO-ES-SECRETA-32"

_DERIVE_KEY_VECTORS = [
    (1, "field", "4d6fa0fe200c3d334ce7eeddcf38f9511dc3ac47044b6ef3c5bc927184199d48"),
    (1, "beacon", "b3e3faeea889680d49a58485b9e477aa5b861fa1d136f7c75477accc9248f7b4"),
    (1, "sign", "88d6b7d8e5f08c14e9ffca9dc682abfb52bcbc1f72c5ab00771b99dba9554ce4"),
    (2, "field", "2a25e29fb86f1bdad47783fbd7b7a1275ac0eabb563295f753f36f57931843b0"),
    (2, "beacon", "29687c33247467b39275f7417ca658488dd58468fc7f928bc8788653e9d6c95e"),
    (2, "sign", "1b0a3e021795b985cfdee1efd3825673927d7fd70ca57757868e433ab21f1c20"),
]

_BEACON_VECTORS = [
    (1, "email", "acme#17f913c43817c1ce399085d7d16fa7f8"),
    (1, "phone", "acme#82a0e4c79d1a0da80791979158cc1711"),
    (2, "email", "acme#63395e18d8d9a0f0f1aaa893a918a929"),
    (2, "phone", "acme#a37f706a4a7beee749f5c5ce2a617c5d"),
]


def _provider_at_version(version: int) -> LocalKeyProvider:
    provider = LocalKeyProvider(_ROOT)
    for _ in range(version - 1):
        provider.rotate(TenantId("acme"))
    return provider


@pytest.mark.parametrize(("version", "purpose", "expected"), _DERIVE_KEY_VECTORS)
def test_derive_key_bytes_do_not_change(version: int, purpose: str, expected: str) -> None:
    provider = _provider_at_version(version)
    assert provider.derive_key(TenantId("acme"), purpose=purpose).hex() == expected


@pytest.mark.parametrize(("version", "field_name", "expected"), _BEACON_VECTORS)
def test_beacon_bytes_do_not_change(version: int, field_name: str, expected: str) -> None:
    provider = _provider_at_version(version)
    fc = EnvelopeFieldCipher(EnvelopeCipher(provider), provider)
    # El valor incluye `=`, `|` y `%` a propósito: el valor no se escapa.
    assert fc.beacon(TenantId("acme"), field_name, "a=b|c%d") == expected


def test_beacon_does_not_collide_between_field_name_and_value() -> None:
    provider = _provider_at_version(1)
    fc = EnvelopeFieldCipher(EnvelopeCipher(provider), provider)
    tenant = TenantId("acme")
    # Sin escapar el nombre, ambos se serializaban como `a=b=c`.
    assert fc.beacon(tenant, "a=b", "c") != fc.beacon(tenant, "a", "b=c")


def test_beacon_encoding_is_injective_when_only_the_field_name_is_escaped() -> None:
    # El nombre escapado nunca contiene `=`, así que el primer `=` de la
    # cadena separa el nombre del valor aunque el valor lleve `=`, `|` o `%`.
    pairs = [("a=b", "c"), ("a", "b=c"), ("a%3Db", "c"), ("a|b", "c=d"), ("a", "b|c%d")]
    encoded = {}
    for name, value in pairs:
        text = f"{escape_component(name)}={value}"
        head, _, tail = text.partition("=")
        assert (head, tail) == (escape_component(name), value)
        assert text not in encoded
        encoded[text] = (name, value)


def test_tenant_key_info_escapes_reserved_characters_in_purpose() -> None:
    provider = _provider_at_version(1)
    tenant = TenantId("acme")
    assert provider._key_info(tenant, "field") == b"tenant=acme|purpose=field|v=1"
    assert (
        provider._key_info(tenant, "x|v=1|purpose=y")
        == b"tenant=acme|purpose=x%7Cv%3D1%7Cpurpose%3Dy|v=1"
    )


def test_derive_key_differs_for_purposes_with_reserved_characters() -> None:
    provider = _provider_at_version(1)
    tenant = TenantId("acme")
    assert provider.derive_key(tenant, purpose="a|v=1") != provider.derive_key(tenant, purpose="a")


def test_escape_component_matches_the_aad_escape() -> None:
    assert escape_component("k=|%") == "k%3D%7C%25"
    assert build_aad(TenantId("acme"), context={"k=|%": "k=|%"}) == (
        b"og-env-v1|tenant=acme|"
        + escape_component("k=|%").encode()
        + b"="
        + escape_component("k=|%").encode()
    )


# --------------------------------------------------------------------------
# Política por campo
# --------------------------------------------------------------------------


def test_default_action_is_encrypt() -> None:
    """Un campo nuevo sin clasificar se protege, no se filtra."""
    policy = default_policy()
    assert policy.action_for("campo_nuevo_sin_clasificar") is CryptoAction.ENCRYPT_AND_SIGN
    assert policy.action_for("tenant_id") is CryptoAction.SIGN_ONLY
    assert policy.action_for("cache_hint") is CryptoAction.DO_NOTHING


def test_index_keys_cannot_be_encrypted_or_carry_pii() -> None:
    policy = default_policy()
    policy.assert_keys_are_safe(["tenant_id", "session_id", "state"])
    with pytest.raises(ValidationError):
        policy.assert_keys_are_safe(["id_number"])
    with pytest.raises(ValidationError):
        policy.assert_keys_are_safe(["campo_desconocido"])


def test_no_pii_field_is_sign_only() -> None:
    """Verificación de arquitectura: ningún campo PII puede ir en claro."""
    policy = default_policy()
    for field_name in ENCRYPTED_FIELDS:
        assert policy.action_for(field_name) is CryptoAction.ENCRYPT_AND_SIGN


def test_apply_policy_classifies() -> None:
    buckets = apply_policy(default_policy(), {"tenant_id": 1, "id_number": 2, "cache_hint": 3})
    assert buckets["sign_only"] == ["tenant_id"]
    assert buckets["encrypt"] == ["id_number"]
    assert buckets["unprotected"] == ["cache_hint"]


def test_with_overrides_is_immutable() -> None:
    base = default_policy()
    extended = base.with_overrides({"campo_tenant": CryptoAction.SIGN_ONLY})
    assert extended.action_for("campo_tenant") is CryptoAction.SIGN_ONLY
    assert base.action_for("campo_tenant") is CryptoAction.ENCRYPT_AND_SIGN


def test_custom_policy_default_action() -> None:
    policy = FieldPolicy(directives={}, default_action=CryptoAction.SIGN_ONLY)
    assert policy.action_for("lo-que-sea") is CryptoAction.SIGN_ONLY


# --------------------------------------------------------------------------
# Crypto-shredding
# --------------------------------------------------------------------------


def test_shredding_makes_data_unrecoverable(
    keys: LocalKeyProvider, cipher: EnvelopeCipher, tenant: TenantId
) -> None:
    envelope = cipher.encrypt(tenant, b"expediente")
    assert shred_tenant_key(keys, tenant) is True
    assert keys.is_shredded(tenant) is True
    with pytest.raises(KeyDestroyedError):
        cipher.decrypt(tenant, envelope)
    # Es idempotente: destruir dos veces no vuelve a "destruir".
    assert shred_tenant_key(keys, tenant) is False


def test_shredding_one_tenant_does_not_affect_another(
    keys: LocalKeyProvider, cipher: EnvelopeCipher, tenant: TenantId, other_tenant: TenantId
) -> None:
    envelope = cipher.encrypt(other_tenant, b"otro expediente")
    shred_tenant_key(keys, tenant)
    assert cipher.decrypt(other_tenant, envelope) == b"otro expediente"


# --------------------------------------------------------------------------
# Caché de material criptográfico
# --------------------------------------------------------------------------


def test_cache_hit_and_miss_accounting() -> None:
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60)
    assert cache.get_or_load("k", lambda: 1) == 1
    assert cache.get_or_load("k", lambda: 2) == 1
    stats = cache.stats()
    assert stats["misses"] == 1
    assert stats["hits"] == 1
    assert stats["loads"] == 1


def test_cache_expires_by_ttl() -> None:
    clock = {"now": 0.0}
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(
        ttl_seconds=10, clock=lambda: clock["now"]
    )
    cache.get_or_load("k", lambda: 1)
    clock["now"] = 11.0
    assert cache.get_or_load("k", lambda: 2) == 2
    assert cache.stats()["expirations"] == 1


def test_atomic_load_prevents_cache_stampede() -> None:
    """La razón de existir de este módulo.

    Con `CachingCryptoMaterialsManager`, al expirar la entrada **todos** los
    hilos fallan a la vez y todos llaman a KMS. Aquí, N hilos que fallan sobre
    la misma clave producen exactamente **una** carga.
    """
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60)
    loads = {"count": 0}
    lock = threading.Lock()
    barrier = threading.Barrier(16)

    def slow_loader() -> int:
        with lock:
            loads["count"] += 1
        time.sleep(0.02)  # simula la latencia de KMS
        return 42

    results: list[int] = []
    results_lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        value = cache.get_or_load("tenant:acme:field", slow_loader)
        with results_lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert loads["count"] == 1, "el cargador se ejecutó más de una vez: hubo cache stampede"
    assert results == [42] * 16
    assert cache.stats()["loads"] == 1


def test_cache_does_not_serialize_across_keys() -> None:
    """Cargar material del tenant A no bloquea al tenant B."""
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60)
    order: list[str] = []

    def loader(name: str, delay: float) -> Any:
        def _load() -> int:
            time.sleep(delay)
            order.append(name)
            return len(name)

        return _load

    slow = threading.Thread(target=lambda: cache.get_or_load("a", loader("lento", 0.05)))
    fast = threading.Thread(target=lambda: cache.get_or_load("b", loader("rapido", 0.0)))
    slow.start()
    time.sleep(0.005)
    fast.start()
    slow.join()
    fast.join()
    assert order == ["rapido", "lento"]


def test_cache_eviction_respects_max_entries() -> None:
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60, max_entries=2)
    for index in range(5):
        cache.get_or_load(f"k{index}", lambda i=index: i)  # type: ignore[misc]
    assert len(cache) <= 2
    assert cache.stats()["evictions"] >= 3


def test_invalidate_prefix_clears_a_tenant() -> None:
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60)
    cache.get_or_load(tenant_cache_key("acme", "field"), lambda: 1)
    cache.get_or_load(tenant_cache_key("acme", "sign"), lambda: 2)
    cache.get_or_load(tenant_cache_key("globex", "field"), lambda: 3)
    assert cache.invalidate_prefix(tenant_cache_prefix("acme")) == 2
    assert tenant_cache_key("globex", "field") in cache


def test_tenant_cache_key_is_injective_across_separators() -> None:
    assert tenant_cache_key("a|b", "c") != tenant_cache_key("a", "b|c")
    assert tenant_cache_key("a:b", "c") != tenant_cache_key("a", "b:c")


def test_invalidating_a_tenant_does_not_reach_a_prefix_lookalike() -> None:
    cache: AtomicMaterialCache[int] = AtomicMaterialCache(ttl_seconds=60)
    cache.get_or_load(tenant_cache_key("a", "x"), lambda: 1)
    cache.get_or_load(tenant_cache_key("a|b", "x"), lambda: 2)
    cache.get_or_load(tenant_cache_key("ab", "x"), lambda: 3)
    assert cache.invalidate_prefix(tenant_cache_prefix("a")) == 1
    assert tenant_cache_key("a|b", "x") in cache
    assert tenant_cache_key("ab", "x") in cache


def test_cache_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError):
        AtomicMaterialCache(ttl_seconds=0)
    with pytest.raises(ValueError):
        AtomicMaterialCache(max_entries=0)


def test_cached_key_provider_only_caches_deterministic_material(
    keys: LocalKeyProvider, tenant: TenantId
) -> None:
    cached = CachedKeyProvider(keys)
    first = cached.derive_key(tenant, purpose="sign")
    second = cached.derive_key(tenant, purpose="sign")
    assert first == second
    assert cached.cache.stats()["loads"] == 1

    # Una clave de datos es aleatoria por operación y NO debe cachearse:
    # reutilizarla con el mismo nonce rompería el cifrado.
    plain_a, _ = cached.data_key_for(tenant)
    plain_b, _ = cached.data_key_for(tenant)
    assert plain_a != plain_b


def test_cached_key_provider_invalidates_on_shred(keys: LocalKeyProvider, tenant: TenantId) -> None:
    """Sin invalidar la caché, el borrado no sería efectivo hasta el TTL."""
    cached = CachedKeyProvider(keys)
    cached.derive_key(tenant, purpose="sign")
    assert len(cached.cache) == 1
    assert cached.shred_tenant_key(tenant) is True
    assert len(cached.cache) == 0
    with pytest.raises(KeyDestroyedError):
        cached.derive_key(tenant, purpose="sign")


def test_hkdf_matches_rfc_5869_case_1_and_rejects_too_long_outputs() -> None:
    okm = hkdf_sha256(
        bytes.fromhex("0b" * 22),
        salt=bytes.fromhex("000102030405060708090a0b0c"),
        info=bytes.fromhex("f0f1f2f3f4f5f6f7f8f9"),
        length=42,
    )
    assert okm.hex() == (
        "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf34007208d5b887185865"
    )
    with pytest.raises(ValueError):
        hkdf_sha256(b"k", info=b"", length=8161)


def test_hkdf_matches_rfc_5869_cases_2_and_3() -> None:
    long_input = hkdf_sha256(
        bytes(range(0x50)),
        salt=bytes(range(0x60, 0xB0)),
        info=bytes(range(0xB0, 0x100)),
        length=82,
    )
    assert long_input.hex() == (
        "b11e398dc80327a1c8e7f78c596a49344f012eda2d4efad8a050cc4c19afa97c"
        "59045a99cac7827271cb41c65e590e09da3275600c2f09b8367793a9aca3db71"
        "cc30c58179ec3e87c14c01d5c1f3434f1d87"
    )
    empty = hkdf_sha256(bytes.fromhex("0b" * 22), salt=b"", info=b"", length=42)
    assert empty.hex() == (
        "8da4e775a563c18f715f802a063c5a31b8a11f5c5ee1879ec3454e5f3c738d2d9d201395faa4b61a96c8"
    )


def test_aad_version_is_optional_and_defaults_to_the_envelope_one() -> None:
    tenant = TenantId("acme")
    assert build_aad(tenant) == b"og-env-v1|tenant=acme"
    assert build_aad(tenant, version="og-aead-v1") == b"og-aead-v1|tenant=acme"


def test_cache_accepts_a_shorter_ttl_per_entry() -> None:
    now = [0.0]
    cache: AtomicMaterialCache[bytes] = AtomicMaterialCache(ttl_seconds=300, clock=lambda: now[0])
    cache.get_or_load("corta", lambda: b"1", ttl_seconds=60)
    cache.get_or_load("larga", lambda: b"1")
    now[0] = 61
    assert "corta" not in cache and "larga" in cache


def test_a_record_id_binds_the_item_to_its_record(
    field_cipher: EnvelopeFieldCipher, tenant: TenantId
) -> None:
    item = {"state": "CREATED", "id_number": "X"}
    encrypted = field_cipher.encrypt_item(tenant, item, record_id="s-1")
    assert field_cipher.decrypt_item(tenant, encrypted, record_id="s-1") == item
    for record_id in ("s-2", None):
        with pytest.raises(DecryptionError):
            field_cipher.decrypt_item(tenant, encrypted, record_id=record_id)
    unsigned = {k: v for k, v in encrypted.items() if k != "__og_signature"}
    with pytest.raises(DecryptionError):
        field_cipher.decrypt_item(tenant, unsigned, record_id="s-1")


@pytest.mark.parametrize(
    "alter",
    [
        {},
        {"state": "APPROVED"},
        {"extra": "agregado"},
        {"__og_env__id_number": None, "id_number": "en claro"},
    ],
    ids=["solo-sin-firma", "campo-cambiado", "campo-agregado", "sobre-por-texto-claro"],
)
def test_a_record_without_signature_is_rejected(
    field_cipher: EnvelopeFieldCipher, tenant: TenantId, alter: dict[str, str | None]
) -> None:
    encrypted = field_cipher.encrypt_item(
        tenant, {"state": "CREATED", "id_number": "X"}, record_id="s-1"
    )
    assert "__og_env__id_number" in encrypted
    del encrypted["__og_signature"]
    altered = {k: v for k, v in {**encrypted, **alter}.items() if v is not None}
    with pytest.raises(DecryptionError, match="no lleva firma"):
        field_cipher.decrypt_item(tenant, altered, record_id="s-1")
