"""Verificación de los tokens de Google, con criptografía real.

El par RSA se genera en la prueba y el JWKS se inyecta: no se toca la red.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402

from onboarding_generico.adapters.gcp.identity import GoogleTokenVerifier  # noqa: E402
from onboarding_generico.adapters.inmemory.security import (  # noqa: E402
    InMemoryConfigProvider,
)
from onboarding_generico.adapters.oidc import AuthenticationError  # noqa: E402
from onboarding_generico.domain.value_objects import TenantId  # noqa: E402
from onboarding_generico.errors import ConfigurationError  # noqa: E402

ISSUER = "https://accounts.google.com"
AUDIENCE = "onboarding-generico"
JWKS_URI = "https://www.googleapis.com/oauth2/v3/certs"
SUBJECT = "109876543210987654321"
KID = "key-1"


def _key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _key()
FOREIGN_KEY = _key()


class _Jwks:
    def __init__(self) -> None:
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(SIGNING_KEY.public_key()))
        self.keys = [{**jwk, "kid": KID, "alg": "RS256", "use": "sig"}]
        self.urls: list[str] = []
        self.failing = False

    def __call__(self, url: str) -> Mapping[str, Any]:
        self.urls.append(url)
        if self.failing:
            raise TimeoutError("sin red")
        return {"keys": self.keys}


class _Config(InMemoryConfigProvider):
    """Mapa `sub`→inquilino; anota las claves pedidas."""

    def __init__(self, mapping: Mapping[str, str]) -> None:
        super().__init__()
        self.mapping = dict(mapping)
        self.asked: list[str] = []
        self.failing = False

    def get(self, key: str, default: str | None = None) -> str | None:
        self.asked.append(key)
        if self.failing:
            raise ConnectionError("sin base")
        return self.mapping.get(key, default)


def _config() -> _Config:
    return _Config({f"google/clients/{SUBJECT}/tenant_id": "acme"})


def _verifier(
    jwks: _Jwks | None = None, config: _Config | None = None, **overrides: str
) -> GoogleTokenVerifier:
    values = {"issuer": ISSUER, "audience": AUDIENCE, "jwks_uri": JWKS_URI, **overrides}
    return GoogleTokenVerifier(config=config or _config(), fetch_jwks=jwks or _Jwks(), **values)


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": SUBJECT,
        "exp": now + 600,
        "iat": now,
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


def _rejected(verifier: GoogleTokenVerifier, token: str) -> None:
    with pytest.raises(AuthenticationError) as caught:
        verifier.verify(token)
    assert caught.value.http_status == 401
    assert caught.value.__cause__ is None


def test_a_valid_token_yields_the_mapped_tenant_and_the_subject_as_principal() -> None:
    jwks, config = _Jwks(), _config()
    identity = _verifier(jwks, config).verify(_token())
    assert identity.tenant_id == TenantId("acme")
    assert identity.principal == SUBJECT
    assert jwks.urls == [JWKS_URI]
    assert config.asked == [f"google/clients/{SUBJECT}/tenant_id"]


def test_the_tenant_never_comes_from_a_claim() -> None:
    identity = _verifier().verify(_token(tenant_id="globex"))
    assert identity.tenant_id == TenantId("acme")


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://atacante.example"},
        {"iss": "accounts.google.com"},
        {"iss": None},
        {"aud": "otro-servicio"},
        {"aud": f"{AUDIENCE}/"},
        {"aud": [AUDIENCE, "otro-servicio"]},
        {"aud": None},
        # Los instantes se calculan dentro de la prueba: al recolectarlos, una batería lenta
        # los dejaría en el pasado.
        lambda now: {"exp": now - 120},
        {"exp": None},
        lambda now: {"exp": str(now + 600)},
        lambda now: {"nbf": now + 600},
        lambda now: {"iat": now + 600},
        {"sub": None},
    ],
)
def test_wrong_claims_are_rejected(overrides: Any) -> None:
    if callable(overrides):
        overrides = overrides(int(time.time()))
    config = _config()
    _rejected(_verifier(config=config), _token(**overrides))
    assert config.asked == []


def test_a_small_clock_skew_is_tolerated() -> None:
    now = int(time.time())
    _verifier().verify(_token(exp=now - 10, nbf=now + 10, iat=now + 10))


@pytest.mark.parametrize(
    "token",
    [
        # Se firman dentro de la prueba: uno vencido se rechazaría por otra razón.
        lambda: _token(FOREIGN_KEY),
        _unsigned_token,
        _hmac_with_public_key_token,
        lambda: str(jwt.encode(_claims(), SIGNING_KEY, algorithm="RS512", headers={"kid": KID})),
        lambda: _token(kid="otra"),
        lambda: _token(kid=None),
        "no-es-un-token",
        "",
        "a" * 9000,
    ],
)
def test_wrong_signature_algorithm_key_or_shape_is_rejected(token: Any) -> None:
    if callable(token):
        token = token()
    config = _config()
    _rejected(_verifier(config=config), token)
    assert config.asked == []


@pytest.mark.parametrize("subject", ["a/tenant_id", "a:b", "..", "a b", "a" * 256, ""])
def test_a_subject_that_could_bend_the_key_is_rejected_before_the_lookup(subject: str) -> None:
    config = _config()
    _rejected(_verifier(config=config), _token(sub=subject))
    assert config.asked == []


@pytest.mark.parametrize("mapping", [{}, {f"google/clients/{SUBJECT}/tenant_id": "NO VALIDO/x"}])
def test_a_subject_without_a_usable_tenant_is_rejected(mapping: dict[str, str]) -> None:
    _rejected(_verifier(config=_Config(mapping)), _token())


def test_a_failing_configuration_denies() -> None:
    config = _config()
    config.failing = True
    _rejected(_verifier(config=config), _token())


def test_a_configuration_error_from_the_lookup_is_an_unrecognised_identity() -> None:
    """El proveedor de Firestore lanza `ConfigurationError` ante una clave que no admite."""

    class _Refusing(_Config):
        def get(self, key: str, default: str | None = None) -> str | None:
            raise ConfigurationError("clave no admitida")

    _rejected(_verifier(config=_Refusing({})), _token())


def test_an_unavailable_jwks_denies() -> None:
    jwks = _Jwks()
    jwks.failing = True
    _rejected(_verifier(jwks), _token())


@pytest.mark.parametrize(
    "overrides",
    [{"issuer": ""}, {"audience": ""}, {"jwks_uri": ""}, {"jwks_uri": "http://jwks.example"}],
)
def test_incomplete_configuration_builds_no_verifier(overrides: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError):
        _verifier(**overrides)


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
    handler = _Capture()
    logger = logging.getLogger("onboarding_generico")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler
    logger.removeHandler(handler)
    logger.setLevel(level)


def test_a_rejection_logs_neither_the_token_nor_its_claims(logs: _Capture) -> None:
    token = _token(aud="audiencia-ajena", email="comercio@ejemplo.invalid")
    _rejected(_verifier(), token)
    assert logs.records
    for secret in (token, "audiencia-ajena", "comercio@ejemplo.invalid", SUBJECT):
        assert secret not in logs.text


def test_a_weak_rsa_key_is_rejected_even_if_the_jwks_publishes_it() -> None:
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505 - clave débil a propósito
    jwks = _Jwks()
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(weak.public_key()))
    jwks.keys = [{**jwk, "kid": KID, "alg": "RS256", "use": "sig"}]
    config = _config()
    _rejected(_verifier(jwks, config), _token(weak))
    assert config.asked == []


@pytest.mark.parametrize(
    "overrides",
    [lambda now: {"iat": None}, lambda now: {"iat": now, "exp": now + 3_600 + 120}],
    ids=["sin-iat", "vida-excesiva"],
)
def test_a_token_without_iat_or_that_lives_too_long_is_rejected(
    overrides: Callable[[int], dict[str, Any]],
) -> None:
    config = _config()
    _rejected(_verifier(config=config), _token(**overrides(int(time.time()))))
    assert config.asked == []


def test_a_token_of_the_documented_lifetime_is_accepted() -> None:
    now = int(time.time())
    assert _verifier().verify(_token(iat=now, exp=now + 3_600))


@pytest.mark.parametrize("value", [None, 7, ["acme"], {"tenant": "acme"}, ""])
def test_a_tenant_map_value_that_is_not_text_denies(value: Any) -> None:
    config = _config()
    config.mapping = {f"google/clients/{SUBJECT}/tenant_id": value}
    _rejected(_verifier(config=config), _token())
