"""Eventos de auditoría que se escriben después de guardar la sesión.

Los casos de uso acumulan aquí lo que hicieron y llaman a `flush` cuando el
guardado ya tuvo éxito: lo que no se guardó no se audita.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ..domain.enums import EventType
from ..domain.events import AuditChain
from ..domain.value_objects import SessionId, TenantId

if TYPE_CHECKING:
    from ..ports import SessionRepository


class PendingAudit:
    """Acumula eventos sin encadenarlos; `flush` los encadena y los escribe.

    El encadenado ocurre en `flush`, con la cadena leída en ese momento. Encadenarlos
    antes usaría una cabeza vieja: si otro caso de uso escribió entretanto, se repetiría
    un número de secuencia y la cadena quedaría rota.
    """

    __slots__ = ("_pending", "_session_id", "_sessions", "_tenant_id")

    def __init__(
        self, sessions: SessionRepository, tenant_id: TenantId, session_id: SessionId
    ) -> None:
        self._sessions = sessions
        self._tenant_id = tenant_id
        self._session_id = session_id
        self._pending: list[tuple[EventType, str, Mapping[str, Any]]] = []

    def append(self, event_type: EventType, *, actor: str, attributes: Mapping[str, Any]) -> None:
        self._pending.append((event_type, actor, attributes))

    def flush(self) -> AuditChain:
        """Escribe lo acumulado y devuelve la cadena. Un fallo se propaga: no se calla."""
        chain = AuditChain(
            self._tenant_id.value,
            self._session_id.value,
            self._sessions.audit_trail(self._tenant_id, self._session_id),
        )
        pending, self._pending = self._pending, []
        for event_type, actor, attributes in pending:
            self._sessions.append_audit_event(
                chain.append(event_type, actor=actor, attributes=attributes)
            )
        return chain


__all__ = ["PendingAudit"]
