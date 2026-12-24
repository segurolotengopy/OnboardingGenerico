"""Cableado de AWS: variables de entorno, máquina de estados, bus y depósito de specs."""

from __future__ import annotations

import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from onboarding_generico.adapters.aws import orchestration, persistence
from onboarding_generico.adapters.aws.orchestration import EventBridgeBus, StepFunctionsSaga
from onboarding_generico.adapters.aws.persistence import (
    DynamoDbFlowSpecRepository,
)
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


def test_the_aws_container_wires_face_match_and_alignment_without_loading_sdks() -> None:
    """En un proceso aparte: ni el módulo ni el armado cargan SDK de nube ni OpenCV."""
    script = """
import sys
from onboarding_generico import container
from onboarding_generico.config import Settings

def heavy():
    return [name for name in ("boto3", "botocore", "cv2", "numpy") if name in sys.modules]

assert heavy() == [], heavy()
arn = "arn:aws:kms:us-east-1:111122223333:key/11111111-2222-3333-4444-555555555555"
built = container.build_aws_container(Settings(cloud_provider="aws", storage_kms_key_arn=arn))
assert type(built.face_match).__name__ == "RekognitionFaceMatch"
assert type(built.alignment).__name__ == "OpenCvAlignment"
assert built.alignment._storage is built.storage
assert built.llm._model_id == ""
assert heavy() == [], heavy()
"""
    source = str(Path(__file__).resolve().parents[2] / "src")
    done = subprocess.run(  # noqa: S603 - intérprete propio y guion literal
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
