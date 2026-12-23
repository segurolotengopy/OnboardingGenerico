"""Verificación de los tokens OIDC de las cuentas de servicio de Google de los comercios.

Cada comercio llama con el token de identidad de **su** cuenta de servicio. El token prueba
quién es (`sub`); el inquilino no viene en él, sale del mapa `sub`→inquilino de la
configuración de plataforma, que el comercio no controla. Sin mapa no hay acceso.

El gateway ya valida el token y la aplicación lo verifica de nuevo. La verificación común
(RS256, JWKS, vigencia) está en `adapters/oidc.py`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Final
from urllib.parse import urlsplit

from ...domain.value_objects import TenantId
from ...errors import ConfigurationError, OnboardingError
from ...observability import get_logger
from ...ports.config_port import ConfigProvider
from ..oidc import (
    AuthenticationError,
    JwksFetcher,
    OidcTokenVerifier,
    RejectedTokenError,
    VerifiedIdentity,
    fetch_jwks_over_https,
)
from ._client import EXTRA

_logger = get_logger("adapters.gcp.identity")

#: El `sub` forma parte de una clave de configuración: sin `/`, `:` ni otros separadores.
_SUBJECT_RE: Final[re.Pattern[str]] = re.compile(r"[0-9A-Za-z_-]{1,255}")
#: Vida máxima admitida de un token (`exp - iat`). Google documenta que los tokens de identidad de
#: una cuenta de servicio valen una hora
#: (https://docs.cloud.google.com/docs/authentication/token-types, consultado el 23/12/2026).
MAX_TOKEN_LIFETIME_SECONDS: Final[int] = 3_600


class GoogleTokenVerifier(OidcTokenVerifier):
    """Valida tokens de identidad del emisor configurado y resuelve su inquilino."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_uri: str,
        config: ConfigProvider,
        fetch_jwks: JwksFetcher = fetch_jwks_over_https,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Configuración incompleta: no se construye y la petición se deniega.
        for value, variable in (
            (issuer, "OG_OIDC_ISSUER"),
            (audience, "OG_OIDC_AUDIENCE"),
            (jwks_uri, "OG_OIDC_JWKS_URI"),
        ):
            if not value:
                raise ConfigurationError("falta la configuración de identidad", variable=variable)
        if urlsplit(jwks_uri).scheme != "https":
            raise ConfigurationError("el JWKS debe ser https", variable="OG_OIDC_JWKS_URI")
        super().__init__(
            issuer=issuer,
            audience=audience,
            jwks_url=jwks_uri,
            required_claims=("exp", "iss", "aud", "sub", "iat"),
            fetch_jwks=fetch_jwks,
            clock=clock,
            logger=_logger,
            extra=EXTRA,
        )
        self._config = config

    def _identity(self, claims: Mapping[str, Any]) -> VerifiedIdentity:
        # Audiencia exacta: PyJWT admitiría una lista que además nombre a otros destinos.
        if claims.get("aud") != self._audience:
            raise RejectedTokenError("audience")
        if claims["exp"] - claims["iat"] > MAX_TOKEN_LIFETIME_SECONDS:
            raise RejectedTokenError("lifetime")
        subject = claims.get("sub")
        if not isinstance(subject, str) or not _SUBJECT_RE.fullmatch(subject):
            raise RejectedTokenError("subject")
        try:
            tenant = self._config.get(f"google/clients/{subject}/tenant_id")
        except Exception:
            raise RejectedTokenError("tenant_lookup") from None
        if not isinstance(tenant, str) or not tenant:
            raise RejectedTokenError("unmapped_subject")
        try:
            tenant_id = TenantId(tenant)
        except OnboardingError:
            raise RejectedTokenError("tenant_map") from None
        return VerifiedIdentity(tenant_id=tenant_id, principal=subject)


__all__ = ["AuthenticationError", "GoogleTokenVerifier", "VerifiedIdentity"]
