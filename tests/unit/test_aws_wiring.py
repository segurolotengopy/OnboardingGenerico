"""Cableado de AWS: variables de entorno, máquina de estados, bus, depósito y claves KMS."""

from __future__ import annotations

from io import BytesIO
from typing import Any

import pytest

from onboarding_generico.adapters.aws import orchestration, persistence
from onboarding_generico.adapters.aws.orchestration import EventBridgeBus, StepFunctionsSaga
from onboarding_generico.adapters.aws.persistence import (
    DynamoDbFlowSpecRepository,
    HierarchicalKeyProvider,
)
from onboarding_generico.adapters.inmemory import InMemoryConfigProvider
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConfigurationError
from onboarding_generico.ports.events_bus import IntegrationEvent

TENANT = TenantId("acme")
SESSION = SessionId("a" * 32)
ARN = "arn:aws:states:us-east-1:111122223333:stateMachine:og-dev-onboarding-saga"


class _Fake:
    """Cliente de boto3 que solo registra las llamadas."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        def call(**kwargs: Any) -> dict[str, Any]:
            self.calls.append((name, kwargs))
            return {
                "executionArn": "arn:x",
                "Entries": [{"EventId": "1"}],
                "Plaintext": b"p",
                "CiphertextBlob": b"c",
                "Body": BytesIO(b"{}"),
            }

        return call


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> _Fake:
    fake = _Fake()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    monkeypatch.setattr(orchestration, "client", lambda service, region: fake)
    return fake


@pytest.mark.parametrize(
    ("variable", "attribute"),
    [
        ("OG_SPECS_BUCKET", "specs_bucket"),
        ("OG_STATE_MACHINE_ARN", "state_machine_arn"),
        ("OG_EVENT_BUS_NAME", "event_bus_name"),
        ("OG_KMS_KEY_ALIAS", "kms_key_alias"),
    ],
)
def test_each_variable_is_read(variable: str, attribute: str) -> None:
    assert getattr(load_settings({variable: "valor"}), attribute) == "valor"
    assert getattr(load_settings({}), attribute) == ""


def test_the_default_key_is_the_platform_one() -> None:
    assert Settings(environment="stg").platform_kms_key_alias == "alias/og-stg-platform"
    assert Settings(kms_key_alias="alias/x").platform_kms_key_alias == "alias/x"


def _event() -> IntegrationEvent:
    return IntegrationEvent(
        event_id="e",
        event_type="og.session.decided",
        tenant_id=TENANT.value,
        session_id=SESSION.value,
        sequence=1,
        occurred_at="",
        payload={},
    )


def test_saga_uses_the_configured_arn(aws: _Fake) -> None:
    StepFunctionsSaga(Settings(state_machine_arn=ARN)).start_verification(TENANT, SESSION, plan={})
    assert aws.calls[0][1]["stateMachineArn"] == ARN


def test_saga_without_arn_fails_only_when_used(aws: _Fake) -> None:
    saga = StepFunctionsSaga(Settings())
    with pytest.raises(ConfigurationError, match="OG_STATE_MACHINE_ARN"):
        saga.start_verification(TENANT, SESSION, plan={})
    assert aws.calls == []


def test_bus_name_comes_from_settings(aws: _Fake) -> None:
    EventBridgeBus(Settings(event_bus_name="og-dev-domain-events")).publish(_event())
    assert aws.calls[0][1]["Entries"][0]["EventBusName"] == "og-dev-domain-events"


def test_bus_without_name_fails_when_used(aws: _Fake) -> None:
    with pytest.raises(ConfigurationError, match="OG_EVENT_BUS_NAME"):
        EventBridgeBus(Settings()).publish(_event())
    assert aws.calls == []


def test_specs_use_the_configured_bucket(aws: _Fake) -> None:
    repo = DynamoDbFlowSpecRepository(Settings(specs_bucket="mis-specs"))
    next(iter(repo.published()), None)
    assert aws.calls[0][1]["Bucket"] == "mis-specs"


def test_specs_without_bucket_are_an_error_not_a_miss(aws: _Fake) -> None:
    with pytest.raises(ConfigurationError, match="OG_SPECS_BUCKET"):
        DynamoDbFlowSpecRepository(Settings()).get_version("k", "1.0.0")


@pytest.mark.parametrize(
    ("tier", "alias"),
    [
        (None, "alias/og-dev-platform"),
        ("standard", "alias/og-dev-platform"),
        ("premium", "alias/og-dev-tenant-acme"),
        ("DEDICADO", "alias/og-dev-tenant-acme"),
    ],
)
def test_only_dedicated_tenants_get_their_own_key(aws: _Fake, tier: str | None, alias: str) -> None:
    config = InMemoryConfigProvider()
    config.register_tenant(TENANT, {} if tier is None else {"tier": tier})
    HierarchicalKeyProvider(Settings(), config).data_key_for(TENANT)
    assert aws.calls[0][1]["KeyId"] == alias


def test_the_encryption_context_key_is_tenant(aws: _Fake) -> None:
    keys = HierarchicalKeyProvider(Settings())
    keys.data_key_for(TENANT, purpose="ekyc-record")
    keys.unwrap(TENANT, b"c", purpose="ekyc-record")
    expected = {"tenant": "acme", "purpose": "ekyc-record"}
    assert [kwargs["EncryptionContext"] for _, kwargs in aws.calls] == [expected, expected]


@pytest.mark.parametrize("tier", ["premiun", "dedicado ", "", 1, ["premium"]])
def test_an_unknown_tier_never_falls_back_to_the_platform_key(aws: _Fake, tier: Any) -> None:
    config = InMemoryConfigProvider()
    config.register_tenant(TENANT, {"tier": tier})
    with pytest.raises(ConfigurationError):
        HierarchicalKeyProvider(Settings(), config).data_key_for(TENANT)
    assert aws.calls == []
