"""El cliente de liveness no sigue redirecciones: la credencial solo llega al proveedor."""

from __future__ import annotations

import io
import json
import urllib.request
import urllib.response
from collections.abc import Callable, Mapping
from email.message import Message

import pytest

from onboarding_generico.adapters.providers.saas_liveness_client import SaasLivenessClient
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ProviderThrottledError, ProviderUnavailableError
from onboarding_generico.ports.secrets import SecretsProvider

_BASE_URL = "https://liveness.example.com"
_TENANT = TenantId("acme")
_SESSION = {"session_id": "ls-1", "client_token": "ficticio", "score": 0.99}


class _Secrets(SecretsProvider):
    def get_secret(self, name: str, *, version: str = "latest") -> str:
        return "valor-ficticio"

    def get_secret_json(self, name: str, *, version: str = "latest") -> Mapping[str, object]:
        raise NotImplementedError

    def rotate(self, name: str) -> str:
        raise NotImplementedError


def _response(
    request: urllib.request.Request, status: int, location: str | None = None
) -> urllib.response.addinfourl:
    headers = Message()
    if location is not None:
        headers["Location"] = location
    body = io.BytesIO(json.dumps(_SESSION).encode("utf-8"))
    response = urllib.response.addinfourl(body, headers, request.full_url, status)
    response.msg = "respuesta"  # type: ignore[attr-defined]
    return response


def _transport(
    monkeypatch: pytest.MonkeyPatch, status: int, location: str | None = None
) -> list[urllib.request.Request]:
    """Sustituye la red: la primera petición recibe `status` y cualquier otra, un 200."""
    requests: list[urllib.request.Request] = []

    def open_(_handler: object, request: urllib.request.Request) -> urllib.response.addinfourl:
        requests.append(request)
        if len(requests) == 1:
            return _response(request, status, location)
        return _response(request, 200)

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", open_)
    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", open_)
    return requests


def _client() -> SaasLivenessClient:
    return SaasLivenessClient(Settings(), _Secrets(), base_url=_BASE_URL)


def _create(client: SaasLivenessClient) -> object:
    return client.create_session(_TENANT)


def _read(client: SaasLivenessClient) -> object:
    return client.get_result(_TENANT, "ls-1", session_id=SessionId.generate())


@pytest.mark.parametrize(
    "location", ["https://otro.example.com/x", "http://otro.example.com/x", "/otra"]
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("call", [_read, _create], ids=["get", "post"])
def test_redirect_is_not_followed(
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[SaasLivenessClient], object],
    status: int,
    location: str,
) -> None:
    requests = _transport(monkeypatch, status, location)

    with pytest.raises(ProviderUnavailableError) as raised:
        call(_client())

    assert [request.full_url.startswith(f"{_BASE_URL}/v1/") for request in requests] == [True]
    assert raised.value.details["status"] == status


@pytest.mark.parametrize("call", [_read, _create], ids=["get", "post"])
def test_successful_response_is_returned(
    monkeypatch: pytest.MonkeyPatch, call: Callable[[SaasLivenessClient], object]
) -> None:
    requests = _transport(monkeypatch, 200)

    assert call(_client()) is not None
    assert [request.get_header("Authorization") for request in requests] == [
        "Bearer valor-ficticio"
    ]


def test_rate_limit_is_still_reported_as_throttling(monkeypatch: pytest.MonkeyPatch) -> None:
    _transport(monkeypatch, 429)

    with pytest.raises(ProviderThrottledError):
        _read(_client())
