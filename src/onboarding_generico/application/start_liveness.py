"""Caso de uso: crear la prueba de vida de un onboarding y atarla a su sesión.

La sesión de liveness la crea el servidor, nunca el cliente (doc 09 §6): este
paso la pide al proveedor y guarda en la sesión a qué onboarding pertenece.
`SubmitSelfie` solo acepta ese identificador, y una sola vez.

El `client_token` es una credencial de un solo reto para el SDK del cliente:
se devuelve en la respuesta y **no** va a registros ni a la auditoría.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..domain.enums import Capability, EventType
from ..domain.events import AuditChain
from ..domain.session import liveness_attempt_ref
from ..domain.value_objects import SessionId, TenantId
from ..errors import DomainError
from ..observability import correlation_scope, get_logger
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.start_liveness")


@dataclass(frozen=True, slots=True)
class StartLivenessCommand:
    """Petición para crear la prueba de vida de una sesión."""

    tenant_id: str
    session_id: str
    principal: str = "svc-requester"
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class StartLivenessResult:
    """Datos que el SDK del cliente necesita para ejecutar el reto."""

    session_id: str
    provider_session_id: str
    client_token: str
    expires_in_seconds: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "liveness_session_id": self.provider_session_id,
            "client_token": self.client_token,
            "expires_in_seconds": self.expires_in_seconds,
        }


class StartLiveness:
    """Crea la sesión de liveness en el proveedor y la ata al onboarding."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: StartLivenessCommand) -> StartLivenessResult:
        tenant_id = TenantId(command.tenant_id)
        session_id = SessionId(command.session_id)
        with correlation_scope(
            correlation_id=command.correlation_id,
            tenant_id=tenant_id.value,
            session_id=session_id.value,
        ):
            self._c.authorization.assert_authorized(
                command.principal, tenant_id, "session:submit_artifact"
            )
            assert_tenant_operational(self._c, tenant_id)
            session = self._c.sessions.get(tenant_id, session_id)
            if session.is_terminal:
                # Se comprueba antes de llamar al proveedor para no crearle una sesión inútil.
                raise DomainError(
                    "no se puede crear la prueba de vida en una sesión terminal",
                    state=str(session.state),
                )
            session.assert_not_expired()
            if not session.has_open_step(Capability.BIOMETRICS_LIVENESS):
                # Cerrado el paso (superado o rechazado) no hay segunda prueba: repetirla hasta
                # aprobar o reemplazar la foto válida abriría una vía de ataque.
                raise DomainError("la sesión no tiene una prueba de vida pendiente")
            created = self._c.liveness.create_session(tenant_id)
            bound = session.bind_liveness_session(created.provider_session_id, created.provider_id)
            self._c.sessions.save(bound, expected_version=session.version)
            # La auditoría va después de guardar y sin el identificador (es también el token).
            chain = AuditChain(
                tenant_id.value,
                session_id.value,
                self._c.sessions.audit_trail(tenant_id, session_id),
            )
            self._c.sessions.append_audit_event(
                chain.append(
                    EventType.LIVENESS_SESSION_CREATED,
                    actor=command.principal,
                    attributes={
                        "provider_id": created.provider_id,
                        "attempt": liveness_attempt_ref(created.provider_session_id),
                    },
                )
            )
            _logger.info(
                "prueba de vida creada y atada a la sesión", provider_id=created.provider_id
            )
            return StartLivenessResult(
                session_id=session_id.value,
                provider_session_id=created.provider_session_id,
                client_token=created.client_token,
                expires_in_seconds=created.expires_in_seconds,
            )


__all__ = ["StartLiveness", "StartLivenessCommand", "StartLivenessResult"]
