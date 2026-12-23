"""Verificación de tokens de Cognito y autorizador de Lambda, con criptografía real.

El par RSA se genera en la prueba y el JWKS se inyecta: no se toca la red.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Iterator, Mapping
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from onboarding_generico.adapters.aws.identity import (  # noqa: E402
    JWKS_MIN_REFRESH_SECONDS,
    JWKS_TTL_SECONDS,
    AuthenticationError,
    CognitoTokenVerifier,
)
from onboarding_generico.config import load_settings  # noqa: E402
from onboarding_generico.container import Container, provision_demo_tenant  # noqa: E402
from onboarding_generico.domain.value_objects import TenantId  # noqa: E402
from onboarding_generico.errors import ConfigurationError  # noqa: E402
from onboarding_generico.handlers.aws import lambda_handlers as aws  # noqa: E402

REGION = "us-east-1"
POOL = "us-east-1_AbCd1234"
ISSUER = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"
CLIENT = "client-acme"
KID = "key-1"
CLAIM_TENANT = "acme"


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _key()
FOREIGN_KEY = _key()


def _jwk(key: rsa.RSAPrivateKey, kid: str = KID) -> dict[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    return {**jwk, "kid": kid, "alg": "RS256", "use": "sig"}


class _Jwks:
    """Proveedor de claves falso que cuenta las descargas."""

    def __init__(self, *keys: dict[str, Any]) -> None:
        self.keys = list(keys) or [_jwk(SIGNING_KEY)]
        self.urls: list[str] = []
        self.failing = False

    def __call__(self, url: str) -> Mapping[str, Any]:
        self.urls.append(url)
        if self.failing:
            raise TimeoutError("sin red")
        return {"keys": self.keys}


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "exp": now + 600,
        "iat": now,
        "token_use": "access",
        "client_id": CLIENT,
        "tenant_id": CLAIM_TENANT,
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def _token(key: rsa.RSAPrivateKey = SIGNING_KEY, kid: str | None = KID, **overrides: Any) -> str:
    headers = {"kid": kid} if kid is not None else {}
    return str(jwt.encode(_claims(**overrides), key, algorithm="RS256", headers=headers))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned_token() -> str:
    header = _b64(json.dumps({"alg": "none", "kid": KID}).encode())
    return f"{header}.{_b64(json.dumps(_claims()).encode())}."


def _hmac_with_public_key_token() -> str:
    """Confusión de algoritmo: HS256 con la clave pública (PEM) como secreto."""
    pem = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = _b64(json.dumps({"alg": "HS256", "kid": KID}).encode())
    signing_input = f"{header}.{_b64(json.dumps(_claims()).encode())}"
    signature = hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _verifier(jwks: _Jwks | None = None, **kwargs: Any) -> CognitoTokenVerifier:
    return CognitoTokenVerifier(
        region=REGION, user_pool_id=POOL, fetch_jwks=jwks or _Jwks(), **kwargs
    )


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return " ".join(f"{r.getMessage()} {r.__dict__}" for r in self.records)


@pytest.fixture
def logs() -> Iterator[_Capture]:
    # El logger del paquete no propaga a la raíz: `caplog` no lo vería.
    handler = _Capture()
    logger = logging.getLogger("onboarding_generico")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


@pytest.fixture(autouse=True)
def _handlers(container: Container) -> Iterator[None]:
    aws.reset_container(container)
    aws.reset_token_verifier(_verifier(allowed_client_ids=(CLIENT,)))
    provision_demo_tenant(container, TenantId(CLAIM_TENANT), principal=CLIENT)
    yield
    aws.reset_container(None)


def _authorize(headers: dict[str, str]) -> dict[str, Any]:
    return aws.lambda_authorizer(
        {
            "headers": headers,
            "httpMethod": "POST",
            "path": "/v1/sessions",
            "methodArn": "arn:aws:execute-api:us-east-1:1:api/stage/POST/v1/sessions",
        },
        None,
    )


def _effect(response: dict[str, Any]) -> str:
    return str(response["policyDocument"]["Statement"][0]["Effect"])


def test_a_valid_token_yields_the_tenant_of_the_claim_and_the_client_as_principal() -> None:
    jwks = _Jwks()
    identity = _verifier(jwks).verify(_token())
    assert identity.tenant_id == TenantId(CLAIM_TENANT)
    assert identity.principal == CLIENT
    assert jwks.urls == [f"{ISSUER}/.well-known/jwks.json"]


def test_the_authorizer_allows_and_fills_the_context_the_api_reads() -> None:
    response = _authorize({"Authorization": f"Bearer {_token()}"})
    assert _effect(response) == "Allow"
    assert response["context"] == {"tenant_id": CLAIM_TENANT, "principal": CLIENT}


def test_client_identity_headers_have_no_effect(container: Container) -> None:
    provision_demo_tenant(container, TenantId("globex"), principal=CLIENT)
    forged = {"x-og-tenant": "globex", "x-og-principal": "admin"}
    response = _authorize({"Authorization": f"Bearer {_token()}", **forged})
    assert response["context"] == {"tenant_id": CLAIM_TENANT, "principal": CLIENT}
    assert _effect(_authorize(forged)) == "Deny"


def test_a_valid_token_without_permission_is_denied() -> None:
    response = _authorize({"Authorization": f"Bearer {_token(tenant_id='sin-permisos')}"})
    assert _effect(response) == "Deny"


@pytest.mark.parametrize("value", ["", "Bearer", "Basic abc", "Bearer a b", "token-suelto"])
def test_a_missing_or_malformed_authorization_header_is_denied(value: str) -> None:
    response = _authorize({"Authorization": value})
    assert _effect(response) == "Deny"
    assert response["context"] == {}


_BAD_TOKENS = {
    "firma de otra clave": (lambda: _token(FOREIGN_KEY), "signature"),
    "alg none": (_unsigned_token, "algorithm"),
    "HS256 con la clave pública": (_hmac_with_public_key_token, "algorithm"),
    "otro emisor": (lambda: _token(iss=f"{ISSUER}x"), "issuer"),
    "sin emisor": (lambda: _token(iss=None), "invalid"),
    "vencido": (lambda: _token(exp=int(time.time()) - 120), "expired"),
    "sin exp": (lambda: _token(exp=None), "invalid"),
    "nbf futuro": (lambda: _token(nbf=int(time.time()) + 600), "invalid"),
    "iat futuro": (lambda: _token(iat=int(time.time()) + 600), None),
    "token de identidad": (lambda: _token(token_use="id"), "token_use"),
    "cliente no permitido": (lambda: _token(client_id="otro-cliente"), "client_id"),
    "sin client_id": (lambda: _token(client_id=None), "client_id"),
    "sin tenant_id": (lambda: _token(tenant_id=None), "tenant_claim"),
    "tenant_id inválido": (lambda: _token(tenant_id="ACME/../otro"), "tenant_claim"),
    "tenant_id con salto de línea": (lambda: _token(tenant_id="acme\n"), "tenant_claim"),
    "tenant_id que no es texto": (lambda: _token(tenant_id=["acme"]), "tenant_claim"),
    "kid desconocido": (lambda: _token(kid="otra"), "unknown_key"),
    "sin kid": (lambda: _token(kid=None), "unknown_key"),
    "no es un JWT": (lambda: "basura", "invalid"),
    "exp como texto": (lambda: _token(exp=str(int(time.time()) + 600)), "time_claim"),
    "nbf como texto": (lambda: _token(nbf=str(int(time.time()))), "time_claim"),
    "iat como texto": (lambda: _token(iat=str(int(time.time()))), "time_claim"),
    "demasiado grande": (lambda: _token(relleno="x" * 9000), "size"),
}


@pytest.mark.parametrize("case", list(_BAD_TOKENS))
def test_a_bad_token_is_rejected_without_leaking_it(case: str, logs: _Capture) -> None:
    build, category = _BAD_TOKENS[case]
    token = build()
    verifier = _verifier(allowed_client_ids=(CLIENT,))
    with pytest.raises(AuthenticationError) as caught:
        verifier.verify(token)
    assert str(caught.value.to_dict()) == str(AuthenticationError().to_dict())
    assert caught.value.__suppress_context__

    response = _authorize({"Authorization": f"Bearer {token}"})
    assert _effect(response) == "Deny"
    assert response["principalId"] == "anonymous"
    assert response["context"] == {}

    logged = [getattr(r, "og_fields", {}) for r in logs.records]
    assert logged and all(set(fields) == {"category"} for fields in logged)
    if category is not None:
        assert {fields["category"] for fields in logged} == {category}
    for secret in (token, CLAIM_TENANT, "ACME/../otro", CLIENT, "otro-cliente"):
        assert secret not in logs.text
        assert secret not in str(response["context"])


def test_the_clock_tolerance_is_small_but_not_zero() -> None:
    assert _verifier().verify(_token(exp=int(time.time()) - 5))


def test_without_an_allow_list_any_client_of_the_pool_is_accepted() -> None:
    assert _verifier().verify(_token(client_id="otro-cliente")).principal == "otro-cliente"


def test_keys_are_cached_until_they_expire() -> None:
    jwks, clock = _Jwks(), _Clock()
    verifier = _verifier(jwks, clock=clock)
    verifier.verify(_token())
    clock.now += JWKS_TTL_SECONDS - 1
    verifier.verify(_token())
    assert len(jwks.urls) == 1
    clock.now += 1
    verifier.verify(_token())
    assert len(jwks.urls) == 2


def test_a_rotated_key_is_picked_up_and_unknown_kids_do_not_flood_cognito() -> None:
    jwks, clock = _Jwks(), _Clock()
    verifier = _verifier(jwks, clock=clock)
    verifier.verify(_token())
    jwks.keys.append(_jwk(FOREIGN_KEY, "key-2"))
    for _ in range(3):
        with pytest.raises(AuthenticationError):
            verifier.verify(_token(FOREIGN_KEY, "key-2"))
    assert len(jwks.urls) == 1
    clock.now += JWKS_MIN_REFRESH_SECONDS
    assert verifier.verify(_token(FOREIGN_KEY, "key-2"))
    assert len(jwks.urls) == 2


def test_expired_keys_are_not_used_when_the_download_fails() -> None:
    jwks, clock = _Jwks(), _Clock()
    verifier = _verifier(jwks, clock=clock)
    verifier.verify(_token())
    jwks.failing = True
    clock.now += JWKS_TTL_SECONDS
    for _ in range(2):
        with pytest.raises(AuthenticationError):
            verifier.verify(_token())
    assert len(jwks.urls) == 2


@pytest.mark.parametrize(
    ("region", "pool"),
    [
        (REGION, ""),
        (REGION, "eu-west-1_AbCd1234"),
        (REGION, "us-east-1_abc/../../x"),
        (REGION, "us-east-1_abc\n"),
        ("evil.example.com#", "evil.example.com#_abc"),
    ],
)
def test_region_and_pool_are_validated_before_building_the_url(region: str, pool: str) -> None:
    with pytest.raises(ConfigurationError):
        CognitoTokenVerifier(region=region, user_pool_id=pool)


def test_an_unconfigured_authorizer_denies() -> None:
    aws.reset_token_verifier(None)
    assert _effect(_authorize({"Authorization": f"Bearer {_token()}"})) == "Deny"


@pytest.mark.parametrize("value", [" , ", ",", "   "])
def test_a_client_list_without_elements_is_a_configuration_error(value: str) -> None:
    with pytest.raises(ConfigurationError):
        load_settings({"OG_COGNITO_ALLOWED_CLIENT_IDS": value})


@pytest.mark.parametrize(("clients", "effect"), [(" , ", "Deny"), ("", "Allow")])
def test_an_empty_client_list_through_the_authorizer(
    monkeypatch: pytest.MonkeyPatch, container: Container, clients: str, effect: str
) -> None:
    """Definida sin elementos deniega; ausente admite cualquier cliente del grupo."""
    monkeypatch.setenv("OG_COGNITO_USER_POOL_ID", POOL)
    monkeypatch.setenv("OG_REGION", REGION)
    monkeypatch.setenv("OG_COGNITO_ALLOWED_CLIENT_IDS", clients)
    monkeypatch.setattr(
        aws, "CognitoTokenVerifier", partial(CognitoTokenVerifier, fetch_jwks=_Jwks())
    )

    def build() -> Container:
        settings = load_settings()
        return replace(container, settings=settings)

    monkeypatch.setattr(aws, "build_container", build)
    aws.reset_container(None)
    assert _effect(_authorize({"Authorization": f"Bearer {_token()}"})) == effect


def test_settings_read_the_pool_and_the_client_list() -> None:
    settings = load_settings(
        {"OG_COGNITO_USER_POOL_ID": POOL, "OG_COGNITO_ALLOWED_CLIENT_IDS": " a, b ,,"}
    )
    assert settings.cognito_user_pool_id == POOL
    assert settings.cognito_allowed_client_ids == ("a", "b")
    assert load_settings({}).cognito_allowed_client_ids == ()
    assert load_settings({"OG_COGNITO_ALLOWED_CLIENT_IDS": ""}).cognito_allowed_client_ids == ()


def test_a_weak_rsa_key_is_rejected_even_if_the_jwks_publishes_it() -> None:
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505 - clave débil a propósito
    with pytest.raises(AuthenticationError):
        _verifier(_Jwks(_jwk(weak))).verify(_token(weak))
