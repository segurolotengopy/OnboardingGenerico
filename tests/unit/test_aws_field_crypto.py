"""`KmsBranchKeyProvider` con dobles de KMS y DynamoDB hechos a mano (sin `boto3`)."""

from __future__ import annotations

import base64
import logging
import secrets
from typing import Any

import pytest

from onboarding_generico.adapters import aead
from onboarding_generico.adapters.aead import AesGcmFieldCipher, TenantKey
from onboarding_generico.adapters.aws import field_crypto
from onboarding_generico.adapters.aws.field_crypto import KmsBranchKeyProvider
from onboarding_generico.adapters.inmemory import InMemoryConfigProvider
from onboarding_generico.config import Settings, load_settings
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
ARN = "arn:aws:kms:us-east-1:111122223333:key/plataforma"


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Aws:
    """KMS, el cliente de DynamoDB y la tabla del almacén de claves."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        self.blobs: dict[bytes, tuple[bytes, str, dict[str, str]]] = {}
        self.aliases = {"alias/og-dev-tenant-acme": "arn:aws:kms:x:1:key/acme"}
        self.states: dict[str, str] = {}
        self.calls: list[str] = []
        self.scheduled: list[tuple[str, int]] = []
        self.before_transaction: Any = None
        self.fail_deletes = 0

    def Table(self, name: str) -> _Aws:  # noqa: N802 - hace también de recurso
        assert name == "og-dev-keystore"
        return self

    # KMS
    def generate_data_key(self, **kw: Any) -> dict[str, Any]:
        self.calls.append("generate_data_key")
        key_id = kw["KeyId"]
        if key_id.startswith("alias/"):
            if key_id not in self.aliases:
                raise _ClientError("NotFoundException")
            key_id = self.aliases[key_id]
        plaintext, blob = secrets.token_bytes(32), secrets.token_bytes(16)
        self.blobs[blob] = (plaintext, key_id, dict(kw["EncryptionContext"]))
        return {"Plaintext": plaintext, "CiphertextBlob": blob, "KeyId": key_id}

    def decrypt(self, **kw: Any) -> dict[str, Any]:
        self.calls.append("decrypt")
        plaintext, key_id, context = self.blobs[kw["CiphertextBlob"]]
        if kw["KeyId"] != key_id or kw["EncryptionContext"] != context:
            raise _ClientError("InvalidCiphertextException")
        return {"Plaintext": plaintext}

    def describe_key(self, **kw: Any) -> dict[str, Any]:
        key_id = kw["KeyId"]
        if key_id not in self.aliases and key_id not in self.aliases.values():
            raise _ClientError("NotFoundException")
        arn = self.aliases.get(key_id, key_id)
        return {"KeyMetadata": {"Arn": arn, "KeyState": self.states.get(arn, "Enabled")}}

    def schedule_key_deletion(self, **kw: Any) -> None:
        self.states[kw["KeyId"]] = "PendingDeletion"
        self.scheduled.append((kw["KeyId"], kw["PendingWindowInDays"]))

    # DynamoDB
    def transact_write_items(self, **kw: Any) -> None:
        if self.before_transaction:
            hook, self.before_transaction = self.before_transaction, None
            hook()
        check, put = (op for op in kw["TransactItems"])
        key = check["ConditionCheck"]["Key"]
        tombstone = (key["branch-key-id"]["S"], key["version"]["S"])
        item = {k: v["S"] for k, v in put["Put"]["Item"].items()}
        new = (item["branch-key-id"], item["version"])
        if tombstone in self.items or new in self.items:
            raise _ClientError("TransactionCanceledException")
        self.items[new] = item

    def get_item(self, **kw: Any) -> dict[str, Any]:
        assert kw["ConsistentRead"] is True
        item = self.items.get((kw["Key"]["branch-key-id"], kw["Key"]["version"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, **kw: Any) -> None:
        item = kw["Item"]
        key = (item["branch-key-id"], item["version"])
        if key in self.items:
            raise _ClientError("ConditionalCheckFailedException")
        self.items[key] = dict(item)

    def delete_item(self, **kw: Any) -> None:
        if self.fail_deletes:
            self.fail_deletes -= 1
            raise RuntimeError("caída a mitad de la destrucción")
        self.items.pop((kw["Key"]["branch-key-id"], kw["Key"]["version"]), None)

    def query(self, **kw: Any) -> dict[str, Any]:
        assert kw["ConsistentRead"] is True
        pk = kw["ExpressionAttributeValues"][":pk"]
        rows = [dict(v) for k, v in sorted(self.items.items()) if k[0] == pk]
        start = kw.get("ExclusiveStartKey", {}).get("n", 0)
        out: dict[str, Any] = {"Items": rows[start : start + 1]}
        if start + 1 < len(rows):
            out["LastEvaluatedKey"] = {"n": start + 1}
        return out

    def versions(self, tenant: str) -> list[str]:
        return sorted(v for t, v in self.items if t == tenant)


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    monkeypatch.setattr(field_crypto, "client", lambda service, region: fake)
    monkeypatch.setattr(field_crypto, "resource", lambda service, region: fake)
    return fake


class _Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _config(tier: Any = None) -> InMemoryConfigProvider:
    config = InMemoryConfigProvider()
    for tenant in (TENANT, OTHER):
        config.register_tenant(tenant, {} if tier is None else {"tier": tier})
    return config


def _provider(
    clock: _Clock | None = None, *, tier: Any = None, **settings: Any
) -> KmsBranchKeyProvider:
    cache: AtomicMaterialCache[bytes] = AtomicMaterialCache(clock=clock or _Clock())
    settings.setdefault("storage_kms_key_arn", ARN)
    return KmsBranchKeyProvider(Settings(**settings), cache, _config(tier))


def test_first_use_creates_one_key_bound_to_the_tenant(aws: _Aws) -> None:
    provider = _provider()
    key = provider.current_key(TENANT)
    assert (key.version, len(key.material)) == (1, 32)
    assert provider.current_key(TENANT) == key
    assert aws.versions("acme") == ["V#0000000001"]
    assert aws.calls == ["generate_data_key"]
    ((_, key_id, context),) = aws.blobs.values()
    assert key_id == ARN and context == {"tenant": "acme", "purpose": "branch-key"}
    assert provider.current_key(OTHER).material != key.material


def test_reading_never_creates_a_key(aws: _Aws) -> None:
    with pytest.raises(DecryptionError):
        _provider().key_for_version(TENANT, 1)
    assert aws.items == {} and aws.calls == []


def test_two_providers_racing_end_with_a_single_first_version(aws: _Aws) -> None:
    first, second = _provider(), _provider()
    winner: list[Any] = []
    aws.before_transaction = lambda: winner.append(second.current_key(TENANT))
    assert first.current_key(TENANT) == winner[0]
    assert aws.versions("acme") == ["V#0000000001"]


def test_a_cancelled_creation_with_nothing_to_read_is_a_conflict(aws: _Aws) -> None:
    def cancel(**kw: Any) -> None:
        raise _ClientError("TransactionCanceledException")

    aws.transact_write_items = cancel  # type: ignore[method-assign]
    with pytest.raises(ConcurrencyError):
        _provider().current_key(TENANT)


def test_wrapped_data_keys_round_trip_and_are_tenant_bound(aws: _Aws) -> None:
    provider = _provider()
    plaintext, wrapped = provider.data_key_for(TENANT, purpose="p")
    assert provider.unwrap(TENANT, wrapped, purpose="p") == plaintext
    provider.current_key(OTHER)
    for tenant, blob, purpose in (
        (OTHER, wrapped, "p"),
        (TENANT, wrapped, "q"),
        (TENANT, wrapped[:-1], "p"),
        (TENANT, wrapped[:-1] + bytes([wrapped[-1] ^ 1]), "p"),
    ):
        with pytest.raises(DecryptionError):
            provider.unwrap(tenant, blob, purpose=purpose)


def test_rotation_keeps_old_data_readable_and_the_index_stable(aws: _Aws) -> None:
    provider = _provider()
    cipher = AesGcmFieldCipher(provider)
    before = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    _, wrapped = provider.data_key_for(TENANT)
    index = cipher.beacon(TENANT, "id_number", "1")
    assert provider.rotate(TENANT) == "v2"
    after = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    assert after["__og_meta"]["key_version"] == "2"
    assert cipher.decrypt_item(TENANT, before, record_id="s") == {"id_number": "1"}
    assert provider.unwrap(TENANT, wrapped)
    assert cipher.beacon(TENANT, "id_number", "1") == index
    assert aws.versions("acme") == ["V#0000000001", "V#0000000002"]


def test_the_aad_alone_binds_data_to_its_tenant(aws: _Aws, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mismo material y misma derivación para los dos: solo cambian los datos asociados."""
    same = TenantKey(1, b"k" * 32)
    monkeypatch.setattr(KmsBranchKeyProvider, "current_key", lambda *_: same)
    monkeypatch.setattr(KmsBranchKeyProvider, "key_for_version", lambda *_: same)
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


def test_the_beacon_digest_differs_between_tenants(aws: _Aws) -> None:
    cipher = AesGcmFieldCipher(_provider())
    own, foreign = (
        cipher.beacon(current, "email", "persona@example.com").partition("#")[2]
        for current in (TENANT, OTHER)
    )
    assert own and foreign and own != foreign


def test_the_encryption_context_alone_binds_the_branch_key(aws: _Aws) -> None:
    """La fila copiada conserva la CMK de plataforma: solo cambia el contexto de cifrado."""
    _provider().current_key(TENANT)
    ((_, version), item) = next(iter(aws.items.items()))
    aws.items[("otro", version)] = {**item, "branch-key-id": "otro"}
    with pytest.raises(DecryptionError):
        _provider().current_key(OTHER)


def test_destroying_one_tenant_key_leaves_the_other_readable(aws: _Aws) -> None:
    cipher = AesGcmFieldCipher(_provider())
    destroyed = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    kept = cipher.encrypt_item(OTHER, {"id_number": "2"}, record_id="s")
    assert _provider().shred_tenant_key(TENANT)
    # Un proveedor nuevo, sin caché: lo que abre sale del almacén.
    reader = AesGcmFieldCipher(_provider())
    with pytest.raises(KeyDestroyedError):
        reader.decrypt_item(TENANT, destroyed, record_id="s")
    assert reader.decrypt_item(OTHER, kept, record_id="s") == {"id_number": "2"}
    assert aws.versions("acme") == ["DESTROYED"]
    assert aws.versions("otro") != ["DESTROYED"]


def test_destruction_reaches_a_warm_instance_after_the_ttl(aws: _Aws) -> None:
    clock = _Clock()
    warm, other = _provider(clock), _provider()
    cipher = AesGcmFieldCipher(warm)
    encrypted = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    cipher.decrypt_item(TENANT, encrypted, record_id="s")
    other.current_key(TENANT)
    assert other.shred_tenant_key(TENANT) and other.is_shredded(TENANT)
    for provider in (other, _provider()):
        with pytest.raises(KeyDestroyedError):
            provider.current_key(TENANT)
    clock.now = 300
    with pytest.raises(KeyDestroyedError):
        cipher.decrypt_item(TENANT, encrypted, record_id="s")
    with pytest.raises(KeyDestroyedError):
        cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    with pytest.raises(KeyDestroyedError):
        warm.rotate(TENANT)
    assert aws.versions("acme") == ["DESTROYED"]
    assert aws.scheduled == []


def test_destruction_can_be_repeated_after_a_partial_failure(aws: _Aws) -> None:
    provider = _provider(dedicated_key_tenants=("acme",))
    provider.current_key(TENANT)
    provider.rotate(TENANT)
    aws.fail_deletes = 1
    with pytest.raises(RuntimeError):
        provider.shred_tenant_key(TENANT)
    with pytest.raises(KeyDestroyedError):
        _provider().current_key(TENANT)
    assert provider.shred_tenant_key(TENANT)
    assert provider.shred_tenant_key(TENANT)  # ya programada: se tolera
    assert aws.versions("acme") == ["DESTROYED"]
    assert aws.scheduled == [("arn:aws:kms:x:1:key/acme", 30)]


def test_dedicated_tenants_use_their_key_and_a_shorter_ttl(aws: _Aws) -> None:
    clock = _Clock()
    provider = _provider(clock, dedicated_key_tenants=("acme",))
    provider.current_key(TENANT)
    ((_, key_id, _),) = aws.blobs.values()
    assert key_id == "arn:aws:kms:x:1:key/acme"
    clock.now = 59
    provider.current_key(TENANT)
    assert aws.calls == ["generate_data_key"]
    clock.now = 60
    provider.current_key(TENANT)
    assert aws.calls[-1] == "decrypt"


def test_a_missing_key_is_an_error_and_never_uses_the_other(aws: _Aws) -> None:
    provider = _provider(dedicated_key_tenants=("otro",))
    with pytest.raises(_ClientError):
        provider.current_key(OTHER)  # dedicado sin alias
    assert aws.blobs == {} and aws.items == {}
    cache: AtomicMaterialCache[bytes] = AtomicMaterialCache()
    with pytest.raises(ConfigurationError, match="OG_STORAGE_KMS_KEY_ARN"):
        KmsBranchKeyProvider(Settings(), cache, _config()).current_key(TENANT)


def test_no_key_material_in_errors_or_logs(aws: _Aws, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    provider = _provider()
    key = provider.current_key(TENANT)
    aws.blobs = {b: (p, "otra", c) for b, (p, _, c) in aws.blobs.items()}
    with pytest.raises(DecryptionError) as failure:
        _provider().current_key(TENANT)
    assert failure.value.__cause__ is None and failure.value.__suppress_context__
    text = f"{key!r} {provider!r} {failure.value!r} {caplog.text}"
    assert repr(key.material)[2:-1] not in text and key.material.hex() not in text


def test_dedicated_tenants_and_ttl_are_read_from_the_environment() -> None:
    settings = load_settings({"OG_DEDICATED_KEY_TENANTS": " acme, otro ,"})
    assert settings.dedicated_key_tenants == ("acme", "otro")
    assert load_settings({}).dedicated_key_tenants == ()
    for env in ({"OG_DEDICATED_KEY_TENANTS": "Mal Escrito"}, {"OG_KEY_CACHE_TTL_SECONDS": "301"}):
        with pytest.raises(ConfigurationError):
            load_settings(env)


@pytest.mark.parametrize(
    ("tier", "listed", "key_id"),
    [
        (None, False, ARN),
        ("standard", False, ARN),
        ("premium", True, "arn:aws:kms:x:1:key/acme"),
        ("DEDICADO", True, "arn:aws:kms:x:1:key/acme"),
    ],
)
def test_the_plan_decides_which_key_wraps(
    aws: _Aws, tier: str | None, listed: bool, key_id: str
) -> None:
    _provider(tier=tier, dedicated_key_tenants=("acme",) if listed else ()).current_key(TENANT)
    ((_, used, _),) = aws.blobs.values()
    assert used == key_id


@pytest.mark.parametrize("tier", ["premium", "dedicated", "Dedicado"])
def test_a_dedicated_tier_missing_from_the_list_is_an_error(aws: _Aws, tier: str) -> None:
    _provider().current_key(TENANT)  # clave anterior al cambio de plan
    for provider in (_provider(tier=tier), _provider(tier=tier, storage_kms_key_arn=ARN)):
        with pytest.raises(ConfigurationError, match="OG_DEDICATED_KEY_TENANTS"):
            provider.current_key(TENANT)
        with pytest.raises(ConfigurationError, match="OG_DEDICATED_KEY_TENANTS"):
            provider.current_key(OTHER)
    assert aws.versions("otro") == []


@pytest.mark.parametrize("tier", ["premiun", "dedicado ", "", 1, ["premium"]])
def test_an_unknown_tier_never_falls_back_to_the_platform_key(aws: _Aws, tier: Any) -> None:
    with pytest.raises(ConfigurationError):
        _provider(tier=tier).current_key(TENANT)
    assert aws.items == {} and aws.calls == []


def test_a_key_wrapped_for_another_plan_asks_for_rotation(aws: _Aws) -> None:
    cipher = AesGcmFieldCipher(_provider())
    old = cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s")
    upgraded = _provider(dedicated_key_tenants=("acme",))
    for call in (
        lambda: upgraded.current_key(TENANT),
        lambda: upgraded.key_for_version(TENANT, 1),
        lambda: upgraded.derive_key(TENANT, purpose="p"),
    ):
        with pytest.raises(ConfigurationError, match="rótela"):
            call()
    assert upgraded.rotate(TENANT) == "v2"
    assert AesGcmFieldCipher(upgraded).decrypt_item(TENANT, old, record_id="s") == {
        "id_number": "1"
    }
    with pytest.raises(ConfigurationError, match="rótela"):
        _provider().current_key(TENANT)  # y al revés, si vuelve al plan compartido


@pytest.mark.parametrize("platform", [ARN, "arn:aws:kms:us-east-1:111122223333:alias/plataforma"])
def test_the_platform_key_is_never_used_as_dedicated_nor_deleted(aws: _Aws, platform: str) -> None:
    aws.aliases["arn:aws:kms:us-east-1:111122223333:alias/plataforma"] = ARN
    aws.aliases["alias/og-dev-tenant-acme"] = ARN  # error de infraestructura
    provider = _provider(dedicated_key_tenants=("acme",), storage_kms_key_arn=platform)
    with pytest.raises(ConfigurationError, match="plataforma"):
        provider.current_key(TENANT)
    assert aws.items == {} and aws.calls == []
    with pytest.raises(ConfigurationError, match="plataforma"):
        provider.shred_tenant_key(TENANT)
    assert aws.scheduled == []
    assert aws.versions("acme") == ["DESTROYED"]  # los datos sí quedan ilegibles
