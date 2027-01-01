"""`FirestoreKeyProvider` con dobles de KMS y Firestore hechos a mano (sin el SDK)."""

from __future__ import annotations

import base64
import logging
from typing import Any

import gcp_firestore_fake
import pytest
from gcp_field_crypto_fake import RING, ContendedFirestore, FailedPrecondition, FakeKms, State

from onboarding_generico.adapters import aead
from onboarding_generico.adapters.aead import AesGcmFieldCipher, TenantKey
from onboarding_generico.adapters.gcp import field_crypto
from onboarding_generico.adapters.gcp.field_crypto import FirestoreKeyProvider
from onboarding_generico.adapters.inmemory import InMemoryConfigProvider
from onboarding_generico.config import Settings
from onboarding_generico.crypto.material_cache import AtomicMaterialCache
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import (
    ConcurrencyError,
    ConfigurationError,
    DecryptionError,
    KeyDestroyedError,
)

TENANT = TenantId("acme")
OTHER = TenantId("otro")
KEY = f"{RING}/cryptoKeys/tenant-acme"


class _Gcp:
    def __init__(self) -> None:
        self.db = ContendedFirestore()
        self.kms = FakeKms("acme", "otro")

    def versions(self, tenant: str) -> list[str]:
        prefix = f"tenants/{tenant}/keys/"
        return sorted(p.removeprefix(prefix) for p in self.db.docs if p.startswith(prefix))


@pytest.fixture()
def gcp(monkeypatch: pytest.MonkeyPatch) -> _Gcp:
    fake = _Gcp()
    monkeypatch.setattr(field_crypto, "firestore_client", lambda *a: fake.db)
    monkeypatch.setattr(field_crypto, "kms_client", lambda: fake.kms)
    monkeypatch.setattr(
        field_crypto, "firestore_transactional", lambda fn: lambda tx: fake.db.run(fn, tx)
    )
    return fake


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _provider(
    clock: _Clock | None = None, *, tier: Any = None, **settings: Any
) -> FirestoreKeyProvider:
    config = InMemoryConfigProvider()
    for tenant in (TENANT, OTHER):
        config.register_tenant(tenant, {} if tier is None else {"tier": tier})
    cache: AtomicMaterialCache[bytes] = AtomicMaterialCache(clock=clock or _Clock())
    settings.setdefault("kms_key_alias", RING)
    return FirestoreKeyProvider(Settings(**settings), cache, config)


def test_first_use_creates_one_key_wrapped_by_the_tenant_key(gcp: _Gcp) -> None:
    provider = _provider()
    key = provider.current_key(TENANT)
    assert (key.version, len(key.material)) == (1, 32)
    assert provider.current_key(TENANT) == key
    assert gcp.versions("acme") == ["0000000001"]
    assert gcp.kms.calls == ["encrypt"]
    ((name, material, aad),) = gcp.kms.blobs.values()
    assert (name, material) == (KEY, key.material)
    assert aad == b"tenant=acme|purpose=branch-key"
    assert key.material not in gcp.db.docs["tenants/acme/keys/0000000001"].values()
    assert provider.current_key(OTHER).material != key.material
    assert _provider().current_key(TENANT) == key


def test_field_cipher_round_trip_and_bindings(gcp: _Gcp) -> None:
    cipher = AesGcmFieldCipher(_provider())
    encrypted = cipher.encrypt_item(TENANT, {"id_number": "1", "country": "BO"}, record_id="s")
    assert cipher.decrypt_item(TENANT, encrypted, record_id="s") == {
        "id_number": "1",
        "country": "BO",
    }
    _provider().current_key(OTHER)
    moved = dict(encrypted)
    moved["__og_env__first_name"] = moved.pop("__og_env__id_number")
    for tenant, item, record in (
        (OTHER, encrypted, "s"),
        (TENANT, encrypted, "t"),
        (TENANT, moved, "s"),
    ):
        with pytest.raises(DecryptionError):
            cipher.decrypt_item(tenant, item, record_id=record)


def test_a_wrapped_key_copied_to_another_tenant_does_not_open(gcp: _Gcp) -> None:
    _provider().current_key(TENANT)
    gcp.db.docs["tenants/otro/keys/0000000001"] = {
        **gcp.db.docs["tenants/acme/keys/0000000001"],
        "kms_key_name": f"{RING}/cryptoKeys/tenant-otro",
    }
    with pytest.raises(DecryptionError) as failure:
        _provider().current_key(OTHER)
    assert failure.value.__cause__ is None and failure.value.__suppress_context__


def test_missing_and_tampered_keys_fail_the_same_way(gcp: _Gcp) -> None:
    provider = _provider()
    _, wrapped = provider.data_key_for(TENANT)
    errors = []
    for blob in (
        wrapped[:-1],
        wrapped[:-1] + bytes([wrapped[-1] ^ 1]),
        (9).to_bytes(4, "big") + wrapped[4:],
    ):
        with pytest.raises(DecryptionError) as failure:
            provider.unwrap(TENANT, blob)
        errors.append(str(failure.value))
    gcp.db.docs["tenants/acme/keys/0000000001"]["wrapped_key"] = b"x" * 48
    with pytest.raises(DecryptionError) as failure:
        _provider().current_key(TENANT)
    errors.append(str(failure.value))
    assert len(set(errors)) == 1


def test_wrapped_data_keys_round_trip_and_are_bound(gcp: _Gcp) -> None:
    provider = _provider()
    plaintext, wrapped = provider.data_key_for(TENANT, purpose="p")
    assert provider.unwrap(TENANT, wrapped, purpose="p") == plaintext
    provider.current_key(OTHER)
    for tenant, purpose in ((OTHER, "p"), (TENANT, "q")):
        with pytest.raises(DecryptionError):
            provider.unwrap(tenant, wrapped, purpose=purpose)


def test_reading_never_creates_a_key(gcp: _Gcp) -> None:
    with pytest.raises(DecryptionError):
        _provider().key_for_version(TENANT, 1)
    assert gcp.db.docs == {} and gcp.kms.calls == []


def test_two_providers_racing_end_with_a_single_first_version(gcp: _Gcp) -> None:
    first, second = _provider(), _provider()
    winner: list[Any] = []
    gcp.db.interleave = lambda: winner.append(second.current_key(TENANT))
    assert first.current_key(TENANT) == winner[0]
    assert gcp.versions("acme") == ["0000000001"]


def test_a_destruction_during_creation_wins(gcp: _Gcp) -> None:
    gcp.db.interleave = lambda: _provider().shred_tenant_key(TENANT)
    with pytest.raises(KeyDestroyedError):
        _provider().current_key(TENANT)
    assert gcp.versions("acme") == ["DESTROYED"]


def test_exhausted_contention_is_a_conflict(gcp: _Gcp) -> None:
    gcp.db.always_abort = True
    with pytest.raises(ConcurrencyError):
        _provider().current_key(TENANT)
    assert gcp.db.docs == {}


def test_rotation_keeps_old_data_readable_and_the_index_stable(gcp: _Gcp) -> None:
    provider = _provider()
    cipher = AesGcmFieldCipher(provider)
    before = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    index = cipher.beacon(TENANT, "id_number", "1")
    assert provider.rotate(TENANT) == "v2"
    after = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    assert after["__og_meta"]["key_version"] == "2"
    assert cipher.decrypt_item(TENANT, before, record_id="s") == {"id_number": "1"}
    assert cipher.beacon(TENANT, "id_number", "1") == index
    assert gcp.versions("acme") == ["0000000001", "0000000002"]


def test_the_aad_alone_binds_data_to_its_tenant(gcp: _Gcp, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mismo material y misma derivación para los dos: solo cambian los datos asociados."""
    same = TenantKey(1, b"k" * 32)
    monkeypatch.setattr(FirestoreKeyProvider, "current_key", lambda *_: same)
    monkeypatch.setattr(FirestoreKeyProvider, "key_for_version", lambda *_: same)
    for module in (aead, field_crypto):
        monkeypatch.setattr(module, "key_info", lambda *a, **k: b"la-misma-derivacion")
    provider = _provider()
    plaintext, wrapped = provider.data_key_for(TENANT)
    assert provider.unwrap(TENANT, wrapped) == plaintext
    with pytest.raises(DecryptionError):
        provider.unwrap(OTHER, wrapped)

    cipher = AesGcmFieldCipher(provider)
    record = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    assert cipher.decrypt_item(TENANT, record, record_id="s") == {"id_number": "1"}
    with pytest.raises(DecryptionError, match="firma"):
        cipher.decrypt_item(OTHER, record, record_id="s")
    body = {k: v for k, v in record.items() if k != aead.SIGNATURE_FIELD}
    salt = base64.b64decode(body[aead.META_FIELD]["salt"])
    forged = {**body, aead.SIGNATURE_FIELD: cipher._sign(OTHER, same, salt, "s", body)}
    with pytest.raises(DecryptionError, match="campo"):
        cipher.decrypt_item(OTHER, forged, record_id="s")


def test_the_beacon_digest_differs_between_tenants(gcp: _Gcp) -> None:
    cipher = AesGcmFieldCipher(_provider())
    own, foreign = (
        cipher.beacon(current, "email", "persona@example.com").partition("#")[2]
        for current in (TENANT, OTHER)
    )
    assert own and foreign and own != foreign


def test_the_kms_aad_alone_binds_the_branch_key(gcp: _Gcp, monkeypatch: pytest.MonkeyPatch) -> None:
    """Los dos usan la misma llave de KMS: solo cambian los datos autenticados."""
    monkeypatch.setattr(FirestoreKeyProvider, "_key_name", lambda *_: KEY)
    _provider().current_key(TENANT)
    gcp.db.docs["tenants/otro/keys/0000000001"] = dict(gcp.db.docs["tenants/acme/keys/0000000001"])
    with pytest.raises(DecryptionError):
        _provider().current_key(OTHER)


def test_destroying_one_tenant_key_leaves_the_other_readable(gcp: _Gcp) -> None:
    cipher = AesGcmFieldCipher(_provider())
    destroyed = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    kept = cipher.encrypt_item(OTHER, {"id_number": "2"}, record_id="s")
    assert _provider().shred_tenant_key(TENANT)
    # Un proveedor nuevo, sin caché: lo que abre sale del almacén.
    reader = AesGcmFieldCipher(_provider())
    with pytest.raises(KeyDestroyedError):
        reader.decrypt_item(TENANT, destroyed, record_id="s")
    assert reader.decrypt_item(OTHER, kept, record_id="s") == {"id_number": "2"}
    assert gcp.versions("acme") == ["DESTROYED"]
    assert gcp.versions("otro") != ["DESTROYED"]


def test_destruction_reaches_a_warm_instance_after_the_ttl(gcp: _Gcp) -> None:
    clock = _Clock()
    warm, other = _provider(clock), _provider()
    cipher = AesGcmFieldCipher(warm)
    encrypted = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    cipher.decrypt_item(TENANT, encrypted, record_id="s")
    assert not other.is_shredded(TENANT)
    assert other.shred_tenant_key(TENANT) and other.is_shredded(TENANT)
    for provider in (other, _provider()):
        with pytest.raises(KeyDestroyedError):
            provider.current_key(TENANT)
    clock.now = 300
    with pytest.raises(KeyDestroyedError):
        cipher.decrypt_item(TENANT, encrypted, record_id="s")
    with pytest.raises(KeyDestroyedError):
        warm.rotate(TENANT)
    assert gcp.versions("acme") == ["DESTROYED"]
    assert gcp.kms.destroyed == [f"{KEY}/cryptoKeyVersions/1"]


@pytest.mark.parametrize("raw", [False, True], ids=["enum", "entero"])
def test_every_usable_kms_version_is_destroyed(gcp: _Gcp, raw: bool) -> None:
    gcp.kms.raw_states = raw
    version = type(gcp.kms.versions[KEY][0])
    gcp.kms.versions[KEY] += [
        version(f"{KEY}/cryptoKeyVersions/2", State.DISABLED),
        version(f"{KEY}/cryptoKeyVersions/3", State.DESTROYED),
    ]
    provider = _provider()
    assert provider.shred_tenant_key(TENANT) and provider.shred_tenant_key(TENANT)
    assert [v.state for v in gcp.kms.versions[KEY]] == [
        State.DESTROY_SCHEDULED,
        State.DESTROY_SCHEDULED,
        State.DESTROYED,
    ]
    assert len(gcp.kms.destroyed) == 2
    assert [v.state for v in gcp.kms.versions[f"{RING}/cryptoKeys/tenant-otro"]] == [State.ENABLED]


def test_a_pending_kms_version_asks_to_repeat(gcp: _Gcp) -> None:
    gcp.kms.versions[KEY][0].state = State.PENDING_GENERATION
    provider = _provider()
    with pytest.raises(ConcurrencyError):
        provider.shred_tenant_key(TENANT)
    assert provider.is_shredded(TENANT)
    gcp.kms.versions[KEY][0].state = State.ENABLED
    assert provider.shred_tenant_key(TENANT)
    assert len(gcp.kms.destroyed) == 1


def test_a_concurrent_kms_destruction_is_tolerated_but_not_a_real_refusal(gcp: _Gcp) -> None:
    real = gcp.kms.destroy_crypto_key_version

    def twice(request: dict[str, Any]) -> None:
        real(request)
        real(request)

    gcp.kms.destroy_crypto_key_version = twice  # type: ignore[method-assign]
    assert _provider().shred_tenant_key(TENANT)

    def refuse(request: dict[str, Any]) -> None:
        raise FailedPrecondition("no")

    gcp.kms.destroy_crypto_key_version = refuse  # type: ignore[method-assign]
    with pytest.raises(FailedPrecondition):
        _provider().shred_tenant_key(OTHER)


def test_destruction_can_be_repeated_after_a_partial_failure(
    gcp: _Gcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider()
    provider.current_key(TENANT)
    provider.rotate(TENANT)
    with monkeypatch.context() as patch:

        def fail(ref: Any) -> None:
            raise RuntimeError("caída a mitad de la destrucción")

        patch.setattr(gcp_firestore_fake.Ref, "delete", fail)
        with pytest.raises(RuntimeError):
            provider.shred_tenant_key(TENANT)
    assert gcp.kms.destroyed == []
    assert provider.is_shredded(TENANT)
    with pytest.raises(KeyDestroyedError):
        _provider().current_key(TENANT)
    assert provider.shred_tenant_key(TENANT)
    assert gcp.versions("acme") == ["DESTROYED"]
    assert len(gcp.kms.destroyed) == 1


def test_repeating_the_destruction_completes_it_after_a_kms_failure(
    gcp: _Gcp, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = _provider()
    provider.current_key(TENANT)
    with monkeypatch.context() as patch:

        def fail(request: dict[str, Any]) -> None:
            raise RuntimeError("KMS no responde")

        patch.setattr(gcp.kms, "destroy_crypto_key_version", fail)
        with pytest.raises(RuntimeError):
            provider.shred_tenant_key(TENANT)
    assert provider.is_shredded(TENANT)  # ya irrecuperable, con KMS pendiente
    assert gcp.kms.destroyed == []
    assert gcp.versions("acme") == ["DESTROYED"]  # solo queda la lápida
    assert provider.shred_tenant_key(TENANT)
    assert len(gcp.kms.destroyed) == 1


def test_dedicated_tenants_have_a_shorter_ttl(gcp: _Gcp) -> None:
    clock = _Clock()
    provider = _provider(clock, tier="premium", dedicated_key_tenants=("acme",))
    provider.current_key(TENANT)
    clock.now = 59
    provider.current_key(TENANT)
    assert gcp.kms.calls == ["encrypt"]
    clock.now = 60
    provider.current_key(TENANT)
    assert gcp.kms.calls[-1] == "decrypt"


@pytest.mark.parametrize("tier", ["premium", "dedicated", "Dedicado"])
def test_a_dedicated_tier_missing_from_the_list_is_an_error(gcp: _Gcp, tier: str) -> None:
    with pytest.raises(ConfigurationError, match="OG_DEDICATED_KEY_TENANTS"):
        _provider(tier=tier).current_key(TENANT)
    assert gcp.db.docs == {} and gcp.kms.calls == []


@pytest.mark.parametrize("tier", ["premiun", "", 1, ["premium"]])
def test_an_unknown_tier_is_an_error(gcp: _Gcp, tier: Any) -> None:
    with pytest.raises(ConfigurationError):
        _provider(tier=tier).current_key(TENANT)
    assert gcp.db.docs == {} and gcp.kms.calls == []


@pytest.mark.parametrize("ring", ["", "alias/og-dev", f"{RING}/cryptoKeys/og-dev-platform"])
def test_a_wrong_key_ring_is_an_error_and_destroys_nothing(gcp: _Gcp, ring: str) -> None:
    provider = _provider(kms_key_alias=ring)
    with pytest.raises(ConfigurationError, match="OG_KMS_KEY_ALIAS"):
        provider.current_key(TENANT)
    with pytest.raises(ConfigurationError, match="OG_KMS_KEY_ALIAS"):
        provider.shred_tenant_key(TENANT)
    assert gcp.kms.destroyed == [] and gcp.kms.calls == []


def test_the_platform_key_is_never_used_nor_destroyed(gcp: _Gcp) -> None:
    platform = f"{RING}/cryptoKeys/og-dev-platform"
    gcp.kms.add_key(platform)
    provider = _provider()
    provider.current_key(TENANT)
    provider.shred_tenant_key(TENANT)
    assert {name for name, _, _ in gcp.kms.blobs.values()} == {KEY}
    assert [v.state for v in gcp.kms.versions[platform]] == [State.ENABLED]


def test_a_tenant_without_a_kms_key_is_a_clear_error(gcp: _Gcp) -> None:
    del gcp.kms.versions[KEY]
    with pytest.raises(ConfigurationError, match="Terraform"):
        _provider().current_key(TENANT)
    assert gcp.db.docs == {}


def test_a_key_wrapped_with_another_ring_asks_for_rotation(gcp: _Gcp) -> None:
    _provider().current_key(TENANT)
    ring = RING + "-nuevo"
    gcp.kms.add_key(f"{ring}/cryptoKeys/tenant-acme")
    moved = _provider(kms_key_alias=ring)
    with pytest.raises(ConfigurationError, match="rótela"):
        moved.current_key(TENANT)
    assert moved.rotate(TENANT) == "v2"
    assert moved.key_for_version(TENANT, 1).version == 1


def test_no_key_material_in_errors_or_logs(gcp: _Gcp, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    provider = _provider()
    key = provider.current_key(TENANT)
    gcp.kms.blobs.clear()
    with pytest.raises(DecryptionError) as failure:
        _provider().current_key(TENANT)
    text = f"{key!r} {provider!r} {failure.value!r} {caplog.text}"
    assert repr(key.material)[2:-1] not in text and key.material.hex() not in text
