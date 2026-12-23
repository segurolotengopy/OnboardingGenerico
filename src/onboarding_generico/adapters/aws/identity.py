"""Verificación de tokens de acceso de Amazon Cognito.

El diseño está en `docs/05-multitenancy-y-aislamiento.md` §3: el requirente presenta un
token de acceso (JWT) de Cognito y el inquilino sale del claim ``tenant_id`` que inyecta
el disparador de pre-generación del token. Nada de lo que declare el cliente fuera del
token firmado cuenta.

La verificación RS256 y la caché del JWKS están en `adapters/oidc.py`; aquí quedan las
reglas propias de Cognito.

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

import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Final

from ...domain.value_objects import TenantId
from ...errors import ConfigurationError, OnboardingError
from ...observability import get_logger
from ..oidc import (
    JWKS_MIN_REFRESH_SECONDS,
    JWKS_TIMEOUT_SECONDS,
    JWKS_TTL_SECONDS,
    LEEWAY_SECONDS,
    MAX_TOKEN_LENGTH,
    AuthenticationError,
    JwksFetcher,
    OidcTokenVerifier,
    RejectedTokenError,
    VerifiedIdentity,
    fetch_jwks_over_https,
)
from ._client import EXTRA

_logger = get_logger("adapters.aws.identity")

_REGION_RE: Final[re.Pattern[str]] = re.compile(r"[a-z]{2}(-gov)?-[a-z]+-[0-9]")
_POOL_SUFFIX_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-zA-Z]{1,55}")


class CognitoTokenVerifier(OidcTokenVerifier):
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
        issuer = f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"
        super().__init__(
            issuer=issuer,
            jwks_url=f"{issuer}/.well-known/jwks.json",
            fetch_jwks=fetch_jwks,
            clock=clock,
            logger=_logger,
            extra=EXTRA,
        )
        self._allowed_client_ids = frozenset(allowed_client_ids)

    def _identity(self, claims: Mapping[str, Any]) -> VerifiedIdentity:
        if claims.get("token_use") != "access":
            raise RejectedTokenError("token_use")
        client_id = claims.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise RejectedTokenError("client_id")
        if self._allowed_client_ids and client_id not in self._allowed_client_ids:
            raise RejectedTokenError("client_id")
        tenant = claims.get("tenant_id")
        if not isinstance(tenant, str):
            raise RejectedTokenError("tenant_claim")
        try:
            tenant_id = TenantId(tenant)
        except OnboardingError:
            raise RejectedTokenError("tenant_claim") from None
        return VerifiedIdentity(tenant_id=tenant_id, principal=client_id)


__all__ = [
    "JWKS_MIN_REFRESH_SECONDS",
    "JWKS_TIMEOUT_SECONDS",
    "JWKS_TTL_SECONDS",
    "LEEWAY_SECONDS",
    "MAX_TOKEN_LENGTH",
    "AuthenticationError",
    "CognitoTokenVerifier",
    "JwksFetcher",
    "VerifiedIdentity",
    "fetch_jwks_over_https",
]
