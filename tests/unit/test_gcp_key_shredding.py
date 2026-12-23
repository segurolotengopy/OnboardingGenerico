"""Destrucción de claves en Cloud KMS: el estado se compara por nombre."""

from __future__ import annotations

from enum import IntEnum
from types import SimpleNamespace
from typing import Any

import pytest

from onboarding_generico.adapters.gcp import persistence
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId

ACME = TenantId("acme")


class _State(IntEnum):
    """Como el enum del SDK: un entero cuyo `str` es el número."""

    ENABLED = 1
    DISABLED = 2
    DESTROYED = 3
    DESTROY_SCHEDULED = 4


class _Kms:
    def __init__(self, states: list[Any]) -> None:
        self.versions = [SimpleNamespace(name=f"v{i}", state=s) for i, s in enumerate(states)]
        self.destroyed: list[str] = []

    def list_crypto_key_versions(self, request: dict[str, str]) -> list[Any]:
        return list(self.versions)

    def destroy_crypto_key_version(self, request: dict[str, str]) -> None:
        self.destroyed.append(request["name"])
        for version in self.versions:
            if version.name == request["name"]:
                version.state = _State.DESTROY_SCHEDULED


def _provider(monkeypatch: pytest.MonkeyPatch, kms: _Kms) -> persistence.TinkKeyProvider:
    monkeypatch.setattr(persistence, "kms_client", lambda: kms)
    return persistence.TinkKeyProvider(Settings())


@pytest.mark.parametrize(
    "states",
    [
        [_State.ENABLED, _State.DISABLED, _State.DESTROYED],
        [1, 2, 3],
    ],
)
def test_shredding_destroys_every_usable_version(
    monkeypatch: pytest.MonkeyPatch, states: list[Any]
) -> None:
    kms = _Kms(states)
    provider = _provider(monkeypatch, kms)
    assert provider.is_shredded(ACME) is False
    assert provider.shred_tenant_key(ACME) is True
    assert kms.destroyed == ["v0", "v1"]
    assert provider.is_shredded(ACME) is True


@pytest.mark.parametrize("states", [[], [1], [_State.DISABLED], [_State.DESTROYED, 5]])
def test_it_is_not_shredded_while_destruction_did_not_happen(
    monkeypatch: pytest.MonkeyPatch, states: list[Any]
) -> None:
    assert _provider(monkeypatch, _Kms(states)).is_shredded(ACME) is False
