"""Pruebas de `RekognitionLiveness` con un cliente falso, sin `boto3` ni red."""

from __future__ import annotations

import re
from typing import Any

import pytest

from onboarding_generico.adapters.aws import ai
from onboarding_generico.adapters.aws.ai import (
    REKOGNITION_SESSION_TTL_SECONDS,
    RekognitionLiveness,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId

#: Patrón y longitud que AWS exige a `ClientRequestToken`.
_TOKEN_PATTERN = re.compile(r"^[a-zA-Z0-9\-_]{1,64}$")


class _FakeRekognition:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create_face_liveness_session(self, **kwargs: Any) -> dict[str, str]:
        self.calls.append(kwargs)
        return {"SessionId": f"sess-{len(self.calls)}"}


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> _FakeRekognition:
    fake_client = _FakeRekognition()
    monkeypatch.setattr(ai, "client", lambda service, region: fake_client)
    return fake_client


def test_each_call_uses_a_distinct_valid_client_request_token(fake: _FakeRekognition) -> None:
    adapter = RekognitionLiveness(Settings())
    tenant = TenantId("acme")
    adapter.create_session(tenant)
    adapter.create_session(tenant)
    tokens = [call["ClientRequestToken"] for call in fake.calls]
    assert tokens[0] != tokens[1]
    assert all(_TOKEN_PATTERN.fullmatch(token) for token in tokens)


@pytest.mark.parametrize(("requested", "expected"), [(300, 180), (60, 60), (180, 180)])
def test_reported_validity_never_exceeds_the_aws_session_lifetime(
    fake: _FakeRekognition, requested: int, expected: int
) -> None:
    session = RekognitionLiveness(Settings()).create_session(
        TenantId("acme"), ttl_seconds=requested
    )
    assert session.expires_in_seconds == expected
    assert session.expires_in_seconds <= REKOGNITION_SESSION_TTL_SECONDS
