"""Eventos de auditoría que los casos de uso acumulan antes de escribirlos.

El guardado final de la sesión y su auditoría son un solo acto (`commit`): lo que no se
guardó no se audita y lo que se guardó siempre queda auditado. `flush` queda para los
eventos que deben constar aunque no haya sesión que guardar junto a ellos.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from ..domain.enums import EventType
from ..domain.events import AuditChain
from ..domain.value_objects import SessionId, TenantId
from ..errors import AuditChainError, AuditSequenceConflictError

if TYPE_CHECKING:
    from ..domain.session import OnboardingSession
    from ..ports import SessionRepository

#: Intentos totales ante una secuencia ocupada por otro escritor.
MAX_SEQUENCE_ATTEMPTS: Final[int] = 3


def verified_session_chain(
    sessions: SessionRepository, tenant_id: TenantId, session_id: SessionId
) -> AuditChain:
    """Cadena de una sesión que se va a decidir; `AuditChainError` si no sirve.

    Además de la integridad, exige que empiece por la creación de la sesión: toda sesión la
    tiene, así que una cadena vacía o sin ese inicio es una auditoría borrada. No detecta el
    recorte del final.
    """
    chain = AuditChain(
        tenant_id.value, session_id.value, sessions.audit_trail(tenant_id, session_id)
    )
    chain.verify()
    events = chain.events
    if not events or events[0].event_type is not EventType.SESSION_CREATED:
        raise AuditChainError("la auditoría no empieza por la creación de la sesión")
    return chain


class PendingAudit:
    """Acumula eventos sin encadenarlos; `commit` o `flush` los encadenan y los escriben.

    El encadenado ocurre al escribir, con la cadena leída en ese momento. Encadenarlos
    antes usaría una cabeza vieja: si otro caso de uso escribió entretanto, se repetiría
    un número de secuencia y la cadena quedaría rota.
    """

    __slots__ = ("_pending", "_session_data", "_session_id", "_sessions", "_tenant_id")

    def __init__(
        self, sessions: SessionRepository, tenant_id: TenantId, session_id: SessionId
    ) -> None:
        self._sessions = sessions
        self._tenant_id = tenant_id
        self._session_id = session_id
        self._pending: list[tuple[EventType, str, Mapping[str, Any]]] = []
        self._session_data: Mapping[str, Any] | None = None

    def append(self, event_type: EventType, *, actor: str, attributes: Mapping[str, Any]) -> None:
        self._pending.append((event_type, actor, attributes))

    def stage_session_data(self, data: Mapping[str, Any]) -> None:
        """Datos cifrados que `commit` guardará junto con la sesión. El último gana."""
        self._session_data = data

    def commit(self, session: OnboardingSession, *, expected_version: int | None) -> AuditChain:
        """Guarda la sesión y escribe lo acumulado como un solo acto (todo o nada).

        Lee la traza, encadena y llama a `save_with_audit`. Si otro escritor ocupó una
        secuencia, relee y reencadena, hasta `MAX_SEQUENCE_ATTEMPTS` intentos en total.
        Un `ConcurrencyError` de versión o cualquier otro fallo se propaga y la sesión
        no queda guardada. Devuelve la cadena completa (con los eventos nuevos).
        """
        for attempt in range(1, MAX_SEQUENCE_ATTEMPTS + 1):
            chain = self._read_chain()
            events = [
                chain.append(event_type, actor=actor, attributes=attributes)
                for event_type, actor, attributes in self._pending
            ]
            try:
                self._sessions.save_with_audit(
                    session,
                    events,
                    expected_version=expected_version,
                    session_data=self._session_data,
                )
            except AuditSequenceConflictError:
                if attempt == MAX_SEQUENCE_ATTEMPTS:
                    raise
                continue
            self._pending = []
            return chain
        raise AssertionError("inalcanzable")  # pragma: no cover

    def flush(self) -> AuditChain:
        """Escribe lo acumulado y devuelve la cadena. Un fallo se propaga: no se calla.

        Si otro escritor ocupa una secuencia, relee la traza y reencadena lo que falta,
        con el mismo tope de intentos que `commit`.
        """
        failures = 0
        chain = self._read_chain()
        while self._pending:
            event_type, actor, attributes = self._pending[0]
            event = chain.append(event_type, actor=actor, attributes=attributes)
            try:
                self._sessions.append_audit_event(event)
            except AuditSequenceConflictError:
                failures += 1
                if failures >= MAX_SEQUENCE_ATTEMPTS:
                    raise
                chain = self._read_chain()
                continue
            self._pending.pop(0)
        return chain

    def _read_chain(self) -> AuditChain:
        return AuditChain(
            self._tenant_id.value,
            self._session_id.value,
            self._sessions.audit_trail(self._tenant_id, self._session_id),
        )


__all__ = ["PendingAudit", "verified_session_chain"]
