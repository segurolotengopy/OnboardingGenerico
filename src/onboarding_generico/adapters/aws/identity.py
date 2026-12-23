"""Verificación de tokens de acceso de Amazon Cognito.

El diseño está en `docs/05-multitenancy-y-aislamiento.md` §3: el requirente presenta un
token de acceso (JWT) de Cognito y el inquilino sale del claim ``tenant_id`` que inyecta
el disparador de pre-generación del token. Nada de lo que declare el cliente fuera del
token firmado cuenta.

Reglas de la verificación:

- El algoritmo está fijado a ``RS256``; el que declare el token nunca decide cómo se
  verifica.
- Las claves públicas salen solo del JWKS del grupo de usuarios configurado, por HTTPS.
  La región y el identificador del grupo se validan antes de armar la URL.
- El token de acceso de Cognito no trae ``aud``: el cliente se controla con ``client_id``.
- Todo fallo produce el mismo `AuthenticationError`. En el registro queda únicamente la
  categoría del fallo, nunca el token ni sus claims.

`jwt` (PyJWT) se importa dentro de la función: regla 3 de `CLAUDE.md`.
"""

from __future__ import annotations

import http.client
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

from ...domain.value_objects import TenantId
from ...errors import ConfigurationError, MissingDependencyError, OnboardingError
from ...observability import get_logger
from ._client import EXTRA

_logger = get_logger("adapters.aws.identity")

_ALGORITHM: Final[str] = "RS256"
_REGION_RE: Final[re.Pattern[str]] = re.compile(r"[a-z]{2}(-gov)?-[a-z]+-[0-9]")
_POOL_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-zA-Z]{1,55}")

#: Vigencia de las claves en memoria.
JWKS_TTL_SECONDS: Final[float] = 3_600.0
#: Separación mínima entre dos descargas: un `kid` inventado no debe provocar una por petición.
JWKS_MIN_REFRESH_SECONDS: Final[float] = 30.0
#: El autorizador responde dentro del límite de API Gateway; la descarga no puede colgarlo.
JWKS_TIMEOUT_SECONDS: Final[float] = 3.0
_JWKS_MAX_BYTES: Final[int] = 64 * 1024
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


class _RejectedError(Exception):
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


def _require_jwt() -> Any:
    """Importa PyJWT con soporte criptográfico, necesario para `RS256`."""
    try:
        import jwt  # import diferido a propósito: ver regla 3 de CLAUDE.md
        import jwt.algorithms
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("PyJWT[crypto]", EXTRA) from exc
    if not jwt.algorithms.has_crypto:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("PyJWT[crypto]", EXTRA)
    return jwt


class CognitoTokenVerifier:
    """Valida tokens de acceso de un grupo de usuarios de Cognito."""

    def __init__(
        self,
        *,
        region: str,
        user_pool_id: str,
        allowed_client_ids: Iterable[str] = (),
        fetch_jwks: JwksFetcher = fetch_jwks_over_https,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _REGION_RE.fullmatch(region):
            raise ConfigurationError("región de AWS con formato inválido", variable="OG_REGION")
        prefix, separator, suffix = user_pool_id.partition("_")
        if prefix != region or not separator or not _POOL_SUFFIX_RE.fullmatch(suffix):
            raise ConfigurationError(
                "identificador de grupo de usuarios ausente, inválido o de otra región",
                variable="OG_COGNITO_USER_POOL_ID",
            )
        self._issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        self._jwks_url = f"{self._issuer}/.well-known/jwks.json"
        self._allowed_client_ids = frozenset(allowed_client_ids)
        self._fetch_jwks = fetch_jwks
        self._clock = clock
        self._keys: dict[str, Any] = {}
        self._loaded_at: float | None = None
        self._attempted_at: float | None = None

    def verify(self, token: str) -> VerifiedIdentity:
        """Devuelve la identidad del token o lanza `AuthenticationError`."""
        jwt = _require_jwt()
        try:
            return self._verify(jwt, token)
        except _RejectedError as exc:
            category = exc.category
        except jwt.ExpiredSignatureError:
            category = "expired"
        except jwt.InvalidSignatureError:
            category = "signature"
        except jwt.InvalidIssuerError:
            category = "issuer"
        except Exception:
            # Fallo cerrado: un token deforme puede hacer fallar al decodificador de
            # formas no tipadas. El detalle no se registra porque puede citar claims.
            category = "invalid"
        _logger.warning("autenticación rechazada", category=category)
        # `from None`: la excepción de origen puede llevar valores del token.
        raise AuthenticationError() from None

    def _verify(self, jwt: Any, token: str) -> VerifiedIdentity:
        if len(token) > MAX_TOKEN_LENGTH:
            raise _RejectedError("size")
        header = jwt.get_unverified_header(token)
        if header.get("alg") != _ALGORITHM:
            raise _RejectedError("algorithm")
        claims = jwt.decode(
            token,
            self._key_for(jwt, header.get("kid")),
            algorithms=[_ALGORITHM],
            issuer=self._issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iss"], "verify_aud": False},
        )
        # PyJWT convierte con `int()` y admitiría una fecha escrita como texto.
        for name in ("exp", "nbf", "iat"):
            if name in claims and type(claims[name]) not in (int, float):
                raise _RejectedError("time_claim")
        # Explícito: no todas las versiones de PyJWT rechazan un `iat` futuro.
        if "iat" in claims and int(claims["iat"]) > time.time() + LEEWAY_SECONDS:
            raise _RejectedError("issued_in_the_future")
        if claims.get("token_use") != "access":
            raise _RejectedError("token_use")
        client_id = claims.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise _RejectedError("client_id")
        if self._allowed_client_ids and client_id not in self._allowed_client_ids:
            raise _RejectedError("client_id")
        tenant = claims.get("tenant_id")
        if not isinstance(tenant, str):
            raise _RejectedError("tenant_claim")
        try:
            tenant_id = TenantId(tenant)
        except OnboardingError:
            raise _RejectedError("tenant_claim") from None
        return VerifiedIdentity(tenant_id=tenant_id, principal=client_id)

    def _key_for(self, jwt: Any, kid: Any) -> Any:
        if not isinstance(kid, str) or not kid:
            raise _RejectedError("unknown_key")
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
            raise _RejectedError("keys_unavailable")
        key = self._keys.get(kid)
        if key is None:
            raise _RejectedError("unknown_key")
        return key

    def _refresh(self, jwt: Any, now: float) -> None:
        try:
            document = self._fetch_jwks(self._jwks_url)
            keys = {
                str(jwk["kid"]): jwt.algorithms.RSAAlgorithm.from_jwk(dict(jwk))
                for jwk in document["keys"]
                if jwk.get("kty") == "RSA" and jwk.get("use", "sig") == "sig"
            }
        except Exception:
            raise _RejectedError("keys_unavailable") from None
        self._keys = keys
        self._loaded_at = now


__all__ = [
    "JWKS_MIN_REFRESH_SECONDS",
    "JWKS_TTL_SECONDS",
    "AuthenticationError",
    "CognitoTokenVerifier",
    "JwksFetcher",
    "VerifiedIdentity",
    "fetch_jwks_over_https",
]
