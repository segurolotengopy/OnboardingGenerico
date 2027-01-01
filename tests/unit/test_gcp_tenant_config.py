"""Configuración y autorización de inquilinos en Firestore (dobles sin el SDK)."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest
from gcp_firestore_fake import Collection, FakeFirestore, Ref

from onboarding_generico.adapters.gcp import _client, tenant_config
from onboarding_generico.adapters.gcp.tenant_config import (
    FirestoreAuthorizationProvider,
    FirestoreConfigProvider,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import DecisionIssuer
from onboarding_generico.domain.tenancy import DEFAULT_TENANT_CONFIG
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import (
    AuthorizationError,
    ConfigurationError,
    MissingDependencyError,
    TenantIsolationError,
)

TENANT = TenantId("acme")
OTHER = TenantId("otro")
CONFIG_PATH = "tenants/acme/meta/config"
GRANT_PATH = "tenants/acme/grants/svc"
SETTINGS = Settings(
    gcp_project="proyecto-de-prueba",
    firestore_database="base-de-prueba",
    firestore_platform_database="plataforma-de-prueba",
)


class _Ref(Ref):
    """Añade `set`, que el doble compartido no tiene."""

    def collection(self, name: str) -> _Collection:
        return _Collection(self._db, f"{self.path}/{name}")

    def set(self, data: dict[str, Any]) -> None:
        self._db.docs[self.path] = dict(data)


class _Collection(Collection):
    def document(self, doc_id: str) -> _Ref:
        # Como el servicio: un identificador es un solo segmento y no puede ser reservado.
        reserved = doc_id.startswith("__") and doc_id.endswith("__")
        if doc_id in ("", ".", "..") or "/" in doc_id or reserved:
            raise ValueError("identificador de documento no válido")
        return _Ref(self._db, f"{self._path}/{doc_id}")


class _Firestore(FakeFirestore):
    def collection(self, name: str) -> _Collection:
        return _Collection(self, name)


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> _Firestore:
    fake = _Firestore()

    def client(project: str, database: str = "(default)") -> _Firestore:
        # La configuración y las concesiones viven en la base de plataforma, nunca en la otra.
        assert (project, database) == ("proyecto-de-prueba", "plataforma-de-prueba")
        return fake

    monkeypatch.setattr(tenant_config, "firestore_client", client)
    return fake


@pytest.fixture()
def config(db: _Firestore) -> FirestoreConfigProvider:
    return FirestoreConfigProvider(SETTINGS)


@pytest.fixture()
def authorization(db: _Firestore) -> FirestoreAuthorizationProvider:
    return FirestoreAuthorizationProvider(SETTINGS)


def test_tenant_config_round_trip_and_unknown_tenant(
    db: _Firestore, config: FirestoreConfigProvider
) -> None:
    assert not config.is_tenant_active(TENANT)
    for read in (config.get_tenant_config, config.get_thresholds, config.get_decision_issuer):
        with pytest.raises(ConfigurationError):
            read(TENANT)
    config.put_tenant_config(TENANT, {"jurisdiction": "BO", "thresholds": {"liveness_min": 0.95}})
    assert config.is_tenant_active(TENANT)
    assert config.get_thresholds(TENANT) == {"liveness_min": 0.95}
    assert config.get_decision_issuer(TENANT) is DecisionIssuer.SIGNALS_ONLY
    assert not config.is_tenant_active(OTHER)
    assert set(db.docs) == {CONFIG_PATH}
    assert db.docs[CONFIG_PATH]["tenant_id"] == "acme"


def test_a_partial_document_is_completed_with_the_defaults(
    db: _Firestore, config: FirestoreConfigProvider
) -> None:
    db.docs[CONFIG_PATH] = {"tenant_id": "acme", "config": "{}"}
    assert config.get_tenant_config(TENANT) == DEFAULT_TENANT_CONFIG
    assert config.is_tenant_active(TENANT)


def test_suspension_takes_effect_on_the_next_read(config: FirestoreConfigProvider) -> None:
    config.put_tenant_config(TENANT)
    assert config.is_tenant_active(TENANT)
    config.put_tenant_config(TENANT, {"active": False})
    assert not config.is_tenant_active(TENANT)


@pytest.mark.parametrize("active", ["false", "true", 1, None, False])
def test_only_a_real_true_keeps_a_tenant_active(
    config: FirestoreConfigProvider, active: Any
) -> None:
    config.put_tenant_config(TENANT, {"active": active})
    assert not config.is_tenant_active(TENANT)


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"config": "{"}, json.JSONDecodeError),
        ({"config": {"active": True}}, json.JSONDecodeError),
        ({}, KeyError),
        ({"config": "[]"}, AttributeError),
    ],
)
def test_a_malformed_config_fails_closed(
    db: _Firestore,
    config: FirestoreConfigProvider,
    fields: dict[str, Any],
    error: type[Exception],
) -> None:
    db.docs[CONFIG_PATH] = {"tenant_id": "acme", **fields}
    with pytest.raises(error):
        config.get_tenant_config(TENANT)


@pytest.mark.parametrize("tier", ["premiun", "dedicado ", "", 1, ["premium"]])
def test_an_unknown_tier_is_a_configuration_error(
    db: _Firestore, config: FirestoreConfigProvider, tier: Any
) -> None:
    with pytest.raises(ConfigurationError):
        config.put_tenant_config(TENANT, {"tier": tier})
    assert not db.docs
    config.put_tenant_config(TENANT, {"tier": "DEDICADO"})
    db.docs[CONFIG_PATH]["config"] = json.dumps({"tier": tier})
    with pytest.raises(ConfigurationError):
        config.get_tenant_config(TENANT)


def test_bolivia_cannot_delegate_the_decision(config: FirestoreConfigProvider) -> None:
    config.put_tenant_config(TENANT, {"jurisdiction": "BO", "decision_issuer": "MIDDLEWARE"})
    with pytest.raises(ConfigurationError):
        config.get_decision_issuer(TENANT)


def test_platform_key_maps_slashes_to_colons(
    db: _Firestore, config: FirestoreConfigProvider
) -> None:
    key = "google/clients/1234567890/tenant_id"
    assert config.get(key) is None
    assert config.get(key, "x") == "x"
    db.docs["platform_config/google:clients:1234567890:tenant_id"] = {"value": "acme"}
    assert config.get(key) == "acme"
    assert config.get("google/clients/999/tenant_id") is None


@pytest.mark.parametrize(
    "key",
    [
        "google:clients:1:tenant_id",
        "google/clients/1:x/tenant_id",
        "",
        "/google",
        "google/",
        "google//tenant_id",
        "google/../tenant_id",
        "..",
        ".",
        "__name__",
    ],
)
def test_an_ambiguous_platform_key_is_rejected(
    db: _Firestore, config: FirestoreConfigProvider, key: str
) -> None:
    db.docs["platform_config/google:clients:1:tenant_id"] = {"value": "acme"}
    with pytest.raises(ConfigurationError):
        config.get(key, "x")


def test_a_platform_document_without_value_fails_closed(
    db: _Firestore, config: FirestoreConfigProvider
) -> None:
    db.docs["platform_config/clave"] = {}
    with pytest.raises(KeyError):
        config.get("clave", "x")


def test_grants_are_per_tenant_and_per_principal(
    authorization: FirestoreAuthorizationProvider,
) -> None:
    authorization.put_grant("svc", TENANT, ["session:create"])
    assert authorization.authorize("svc", TENANT, "session:create")
    authorization.assert_authorized("svc", TENANT, "session:create")
    assert not authorization.authorize("svc", TENANT, "tenant:purge")
    assert not authorization.authorize("svc", OTHER, "session:create")
    assert not authorization.authorize("otro-svc", TENANT, "session:create")
    with pytest.raises(AuthorizationError):
        authorization.assert_authorized("svc", OTHER, "session:create")
    with pytest.raises(ConfigurationError):
        authorization.put_grant("svc", TENANT, ["inventada"])


def test_revoking_takes_effect_on_the_next_read(
    authorization: FirestoreAuthorizationProvider,
) -> None:
    authorization.put_grant("svc", TENANT, ["session:create"])
    assert authorization.authorize("svc", TENANT, "session:create")
    authorization.put_grant("svc", TENANT, [])
    assert not authorization.authorize("svc", TENANT, "session:create")


def test_a_document_of_another_tenant_is_rejected_on_read(
    db: _Firestore,
    config: FirestoreConfigProvider,
    authorization: FirestoreAuthorizationProvider,
) -> None:
    config.put_tenant_config(OTHER)
    authorization.put_grant("svc", OTHER, ["session:create"])
    db.docs[CONFIG_PATH] = db.docs.pop("tenants/otro/meta/config")
    db.docs[GRANT_PATH] = db.docs.pop("tenants/otro/grants/svc")
    with pytest.raises(TenantIsolationError):
        config.get_tenant_config(TENANT)
    with pytest.raises(TenantIsolationError):
        config.is_tenant_active(TENANT)
    with pytest.raises(TenantIsolationError):
        authorization.authorize("svc", TENANT, "session:create")


def test_a_grant_of_another_principal_grants_nothing(
    db: _Firestore, authorization: FirestoreAuthorizationProvider
) -> None:
    authorization.put_grant("jefe", TENANT, ["tenant:purge"])
    db.docs[GRANT_PATH] = db.docs.pop("tenants/acme/grants/jefe")
    assert not authorization.authorize("svc", TENANT, "tenant:purge")


@pytest.mark.parametrize(
    "actions",
    ["tenant:purge-disabled", "tenant:purge", {"tenant:purge": False}, ["tenant:purge", 1], None],
)
def test_a_malformed_grant_grants_nothing(
    db: _Firestore, authorization: FirestoreAuthorizationProvider, actions: Any
) -> None:
    authorization.put_grant("svc", TENANT, ["tenant:purge"])
    db.docs[GRANT_PATH]["actions"] = actions
    assert not authorization.authorize("svc", TENANT, "tenant:purge")


@pytest.mark.parametrize("principal", ["", ".", "..", "a/b", "svc/x/y", "__name__"])
def test_a_principal_that_is_not_a_document_id_is_denied(
    db: _Firestore, authorization: FirestoreAuthorizationProvider, principal: str
) -> None:
    assert not authorization.authorize(principal, TENANT, "session:create")
    with pytest.raises(ConfigurationError):
        authorization.put_grant(principal, TENANT, ["session:create"])
    assert not db.docs


def test_a_missing_sdk_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "google.cloud.firestore", None)
    _client.firestore_client.cache_clear()
    with pytest.raises(MissingDependencyError):
        FirestoreConfigProvider(SETTINGS).get_tenant_config(TENANT)


@pytest.mark.parametrize("value", [None, "", 0, ["acme"], {"id": "acme"}])
def test_a_platform_value_that_is_not_text_is_an_absent_key(
    db: _Firestore, config: FirestoreConfigProvider, value: Any
) -> None:
    db.docs["platform_config/clave"] = {"value": value}
    assert config.get("clave") is None
    assert config.get("clave", "x") == "x"


@pytest.mark.parametrize("jurisdiction", ["bo", " BO ", "Bo\t"])
def test_bolivia_rule_ignores_case_and_spaces(
    config: FirestoreConfigProvider, jurisdiction: str
) -> None:
    config.put_tenant_config(
        TENANT, {"jurisdiction": jurisdiction, "decision_issuer": "MIDDLEWARE"}
    )
    with pytest.raises(ConfigurationError):
        config.get_decision_issuer(TENANT)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (False, False),
        (True, True),
        (0, True),
        (0.0, True),
        ("0", True),
        ("false", True),
        (None, True),
        ([], True),
    ],
)
def test_only_a_real_false_turns_off_the_mrz_requirement(
    db: _Firestore, config: FirestoreConfigProvider, stored: Any, expected: bool
) -> None:
    config.put_tenant_config(TENANT, {"thresholds": {"require_mrz": stored}})
    assert config.get_thresholds(TENANT)["require_mrz"] is expected
