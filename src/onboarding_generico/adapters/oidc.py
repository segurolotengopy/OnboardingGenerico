"""Verificación de tokens OIDC firmados con RS256, común a los adaptadores de identidad.

Aquí vive lo que no depende del emisor; cada adaptador define su emisor, sus claims
obligatorios y cómo obtiene el inquilino.

Reglas de la verificación:

- El algoritmo está fijado a ``RS256``; el que declare el token nunca decide cómo se
  verifica.
- Las claves públicas salen solo del JWKS configurado, por HTTPS.
- Todo fallo produce el mismo `AuthenticationError`. En el registro queda únicamente la
  categoría del fallo, nunca el token ni sus claims.

`jwt` (PyJWT) se importa dentro de la función: regla 3 de `CLAUDE.md`.
"""

from __future__ import annotations

import abc
import http.client
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from ..domain.value_objects import TenantId
from ..errors import MissingDependencyError, OnboardingError
from ..observability import StructuredLogger

_ALGORITHM: Final[str] = "RS256"

#: Vigencia de las claves en memoria.
JWKS_TTL_SECONDS: Final[float] = 3_600.0
#: Separación mínima entre dos descargas: un `kid` inventado no debe provocar una por petición.
JWKS_MIN_REFRESH_SECONDS: Final[float] = 30.0
#: La verificación ocurre dentro de la petición; la descarga no puede colgarla.
JWKS_TIMEOUT_SECONDS: Final[float] = 3.0
_JWKS_MAX_BYTES: Final[int] = 64 * 1024
#: Tamaño mínimo de una clave RSA; una menor se descarta aunque el JWKS la publique.
MIN_RSA_KEY_BITS: Final[int] = 2048
#: Tolerancia de reloj para `exp`, `nbf` e `iat`.
LEEWAY_SECONDS: Final[int] = 30
#: Tamaño máximo del token; más allá no se decodifica.
MAX_TOKEN_LENGTH: Final[int] = 8 * 1024

#: Recibe la URL del JWKS y devuelve el documento ya decodificado.
JwksFetcher = Callable[[str], Mapping[str, Any]]


class AuthenticationError(OnboardingError):
    """No se pudo autenticar la petición. El motivo no se informa al cliente."""

    code = "OG_UNAUTHORIZED"
    retryable = False
    http_status = 401

    def __init__(self) -> None:
        super().__init__("no autenticado")


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    """Identidad extraída de un token cuya firma y claims ya se comprobaron."""

    tenant_id: TenantId
    principal: str


class RejectedTokenError(Exception):
    """Rechazo interno; `category` es lo único que llega al registro."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def fetch_jwks_over_https(url: str) -> Mapping[str, Any]:
    """Descarga el JWKS. Solo HTTPS, sin seguir redirecciones y con tiempo de espera."""
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise ValueError("el JWKS solo se descarga por https")
    connection = http.client.HTTPSConnection(parts.netloc, timeout=JWKS_TIMEOUT_SECONDS)
    try:
        connection.request("GET", parts.path)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("respuesta inesperada del JWKS")
        raw = response.read(_JWKS_MAX_BYTES + 1)
    finally:
        connection.close()
    if len(raw) > _JWKS_MAX_BYTES:
        raise ValueError("JWKS demasiado grande")
    document = json.loads(raw)
    if not isinstance(document, Mapping):
        raise ValueError("JWKS con forma inesperada")
    return document


def _require_jwt(extra: str) -> Any:
    """Importa PyJWT con soporte criptográfico, necesario para `RS256`."""
    try:
        import jwt  # import diferido a propósito: ver regla 3 de CLAUDE.md
        import jwt.algorithms
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("PyJWT[crypto]", extra) from exc
    if not jwt.algorithms.has_crypto:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("PyJWT[crypto]", extra)
    return jwt


class OidcTokenVerifier(abc.ABC):
    """Base de los verificadores: firma, emisor, audiencia y vigencia contra un JWKS."""

    def __init__(
        self,
        *,
        issuer: str,
        jwks_url: str,
        fetch_jwks: JwksFetcher,
        clock: Callable[[], float],
        logger: StructuredLogger,
        extra: str,
        audience: str | None = None,
        required_claims: tuple[str, ...] = ("exp", "iss"),
    ) -> None:
        self._issuer = issuer
        self._jwks_url = jwks_url
        #: `None`: el emisor no usa `aud` y la subclase controla al cliente por otro claim.
        self._audience = audience
        self._required_claims = required_claims
        self._logger = logger
        self._extra = extra
        self._fetch_jwks = fetch_jwks
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._loaded_at: float | None = None
        self._attempted_at: float | None = None

    def verify(self, token: str) -> VerifiedIdentity:
        """Devuelve la identidad del token o lanza `AuthenticationError`."""
        jwt = _require_jwt(self._extra)
        try:
            return self._identity(self._claims(jwt, token))
        except RejectedTokenError as exc:
            category = exc.category
        except jwt.ExpiredSignatureError:
            category = "expired"
        except jwt.InvalidSignatureError:
            category = "signature"
        except jwt.InvalidIssuerError:
            category = "issuer"
        except jwt.InvalidAudienceError:
            category = "audience"
        except Exception:
            # Fallo cerrado: un token deforme puede hacer fallar al decodificador de
            # formas no tipadas. El detalle no se registra porque puede citar claims.
            category = "invalid"
        self._logger.warning("autenticación rechazada", category=category)
        # `from None`: la excepción de origen puede llevar valores del token.
        raise AuthenticationError() from None

    @abc.abstractmethod
    def _identity(self, claims: Mapping[str, Any]) -> VerifiedIdentity:
        """Identidad que sale de unos claims ya verificados."""

    def _claims(self, jwt: Any, token: str) -> Mapping[str, Any]:
        if len(token) > MAX_TOKEN_LENGTH:
            raise RejectedTokenError("size")
        header = jwt.get_unverified_header(token)
        if header.get("alg") != _ALGORITHM:
            raise RejectedTokenError("algorithm")
        options: dict[str, Any] = {"require": list(self._required_claims)}
        if self._audience is None:
            options["verify_aud"] = False
        claims: Mapping[str, Any] = jwt.decode(
            token,
            self._key_for(jwt, header.get("kid")),
            algorithms=[_ALGORITHM],
            issuer=self._issuer,
            audience=self._audience,
            leeway=LEEWAY_SECONDS,
            options=options,
        )
        # PyJWT convierte con `int()` y admitiría una fecha escrita como texto.
        for name in ("exp", "nbf", "iat"):
            if name in claims and type(claims[name]) not in (int, float):
                raise RejectedTokenError("time_claim")
        # Explícito: no todas las versiones de PyJWT rechazan un `iat` futuro.
        if "iat" in claims and int(claims["iat"]) > time.time() + LEEWAY_SECONDS:
            raise RejectedTokenError("issued_in_the_future")
        return claims

    def _key_for(self, jwt: Any, kid: Any) -> Any:
        if not isinstance(kid, str) or not kid:
            raise RejectedTokenError("unknown_key")
        now = self._clock()
        expired = self._loaded_at is None or now - self._loaded_at >= JWKS_TTL_SECONDS
        # Un `kid` desconocido puede ser una rotación de claves: se vuelve a descargar.
        if (expired or kid not in self._keys) and (
            self._attempted_at is None or now - self._attempted_at >= JWKS_MIN_REFRESH_SECONDS
        ):
            self._attempted_at = now
            self._refresh(jwt, now)
            expired = False
        if expired:
            raise RejectedTokenError("keys_unavailable")
        key = self._keys.get(kid)
        if key is None:
            raise RejectedTokenError("unknown_key")
        return key

    def _refresh(self, jwt: Any, now: float) -> None:
        try:
            document = self._fetch_jwks(self._jwks_url)
            loaded = {
                str(jwk["kid"]): jwt.algorithms.RSAAlgorithm.from_jwk(dict(jwk))
                for jwk in document["keys"]
                if jwk.get("kty") == "RSA" and jwk.get("use", "sig") == "sig"
            }
            keys = {kid: key for kid, key in loaded.items() if key.key_size >= MIN_RSA_KEY_BITS}
        except Exception:
            raise RejectedTokenError("keys_unavailable") from None
        self._keys = keys
        self._loaded_at = now


__all__ = [
    "JWKS_MIN_REFRESH_SECONDS",
    "JWKS_TIMEOUT_SECONDS",
    "JWKS_TTL_SECONDS",
    "LEEWAY_SECONDS",
    "MAX_TOKEN_LENGTH",
    "MIN_RSA_KEY_BITS",
    "AuthenticationError",
    "JwksFetcher",
    "OidcTokenVerifier",
    "RejectedTokenError",
    "VerifiedIdentity",
    "fetch_jwks_over_https",
]
