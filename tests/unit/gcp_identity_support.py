"""Doble del verificador de tokens de Google para las pruebas de los manejadores.

Solo admite los tokens que él mismo emitió, por igualdad exacta: no es más permisivo
que el verificador real, cuyas reglas se prueban en `test_gcp_identity.py`.
"""

from __future__ import annotations

from onboarding_generico.adapters.oidc import AuthenticationError, VerifiedIdentity
from onboarding_generico.domain.value_objects import TenantId


class StubVerifier:
    def __init__(self) -> None:
        self._issued: dict[str, VerifiedIdentity] = {}

    def issue(self, tenant: str, principal: str) -> str:
        token = f"token-{len(self._issued)}"
        self._issued[token] = VerifiedIdentity(tenant_id=TenantId(tenant), principal=principal)
        return token

    def verify(self, token: str) -> VerifiedIdentity:
        identity = self._issued.get(token)
        if identity is None:
            raise AuthenticationError()
        return identity
