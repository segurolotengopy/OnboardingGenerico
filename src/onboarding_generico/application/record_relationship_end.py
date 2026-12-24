"""Caso de uso: registrar el fin de la relación comercial con un titular.

El plazo de retención corre desde esa fecha, que solo conoce el comercio. Se copia a cada
expediente decidido del titular, así desaparece con la purga y no alcanza a una relación
posterior. Una corrección solo puede mover la fecha hacia adelante: una anterior acortaría el
plazo.

El aviso solo alcanza a las sesiones creadas hasta `ended_at`. Las posteriores son de una
relación nueva: no se tocan, sea cual sea su estado, y se informan aparte; así un aviso viejo
o repetido no deja purgable el expediente de la relación vigente.

Ni el registro ni la auditoría llevan el `subject_ref`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ..domain.enums import EventType, SessionState
from ..domain.session import OnboardingSession
from ..domain.value_objects import SubjectRef, TenantId, utc_now
from ..errors import DomainError, SubjectNotFoundError, ValidationError
from ..observability import correlation_scope, get_logger
from .pending_audit import PendingAudit

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.record_relationship_end")

#: Estados con decisión: los únicos que registran el fin de la relación.
_DECIDED_STATES: frozenset[SessionState] = frozenset(
    {SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED}
)


@dataclass(frozen=True, slots=True)
class RecordRelationshipEndCommand:
    tenant_id: str
    subject_ref: str
    #: Fecha y hora ISO 8601 con zona.
    ended_at: str
    principal: str = "svc-requester"
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class RecordRelationshipEndResult:
    """Identificadores de sesión según lo que pasó con cada una."""

    updated: tuple[str, ...]
    #: Ya tenían esa fecha, o una purga los reservó y no se tocan.
    unchanged: tuple[str, ...]
    #: Sesiones sin decisión: no se marcan.
    undecided: tuple[str, ...]
    #: Sesiones creadas después de `ended_at`: son de una relación nueva y no se tocan.
    later_relationship: tuple[str, ...]
    #: La fecha registrada no se puede leer: no se sobrescribe y requiere corrección.
    unreadable: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "updated": list(self.updated),
            "unchanged": list(self.unchanged),
            "undecided": list(self.undecided),
            "later_relationship": list(self.later_relationship),
            "unreadable": list(self.unreadable),
        }


class RecordRelationshipEnd:
    """Anota el fin de la relación en los expedientes decididos que el aviso alcanza."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: RecordRelationshipEndCommand) -> RecordRelationshipEndResult:
        tenant_id = TenantId(command.tenant_id)
        with correlation_scope(correlation_id=command.correlation_id, tenant_id=tenant_id.value):
            self._c.authorization.assert_authorized(
                command.principal, tenant_id, "subjects:lifecycle"
            )
            if not isinstance(command.subject_ref, str):
                raise ValidationError("subject_ref debe ser texto", field="subject_ref")
            subject = SubjectRef(command.subject_ref)
            ended_at = _parse_ended_at(command.ended_at)
            sessions = self._c.sessions.list_by_subject(tenant_id, subject)
            if not sessions:
                raise SubjectNotFoundError("el titular no tiene expedientes")

            # Todas las fechas se comparan antes de escribir: un 409 no cambia ninguna.
            pending: list[tuple[OnboardingSession, datetime | None]] = []
            unchanged: list[str] = []
            undecided: list[str] = []
            later: list[str] = []
            unreadable: list[str] = []
            for session in sessions:
                if session.created_at > ended_at:
                    later.append(session.session_id.value)
                    continue
                if session.state not in _DECIDED_STATES:
                    undecided.append(session.session_id.value)
                    continue
                if session.is_claimed_for_purge:
                    # Cambiar la fecha no detiene el borrado y dejaría el plazo vigente.
                    unchanged.append(session.session_id.value)
                    continue
                try:
                    previous = session.relationship_ended_at
                except ValidationError:
                    # Sobrescribirla podría acortar un plazo legal.
                    _logger.warning("fecha de fin de relación ilegible: no se modifica")
                    unreadable.append(session.session_id.value)
                    continue
                if previous is not None and ended_at < previous:
                    raise DomainError(
                        "la fecha es anterior a la registrada: solo se corrige hacia adelante",
                        field="ended_at",
                    )
                if previous == ended_at:
                    unchanged.append(session.session_id.value)
                else:
                    pending.append((session, previous))

            updated: list[str] = []
            for session, previous in pending:
                self._record(tenant_id, session, ended_at, previous, command.principal)
                updated.append(session.session_id.value)

            _logger.info(
                "fin de relación registrado",
                updated=len(updated),
                unchanged=len(unchanged),
                undecided=len(undecided),
                later_relationship=len(later),
                unreadable=len(unreadable),
            )
            return RecordRelationshipEndResult(
                updated=tuple(updated),
                unchanged=tuple(unchanged),
                undecided=tuple(undecided),
                later_relationship=tuple(later),
                unreadable=tuple(unreadable),
            )

    def _record(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ended_at: datetime,
        previous: datetime | None,
        principal: str,
    ) -> None:
        audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
        audit.append(
            EventType.RELATIONSHIP_ENDED,
            actor=principal,
            attributes={
                "relationship_ended_at": ended_at.isoformat(),
                "previous_relationship_ended_at": previous.isoformat() if previous else None,
            },
        )
        audit.commit(session.with_relationship_end(ended_at), expected_version=session.version)


def _parse_ended_at(value: str) -> datetime:
    """Fecha con zona y no futura, normalizada a UTC."""
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError
        moment = moment.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValidationError(
            "ended_at debe ser una fecha ISO 8601 con zona", field="ended_at"
        ) from exc
    if moment > utc_now():
        raise ValidationError("ended_at no puede ser una fecha futura", field="ended_at")
    return moment


__all__ = [
    "RecordRelationshipEnd",
    "RecordRelationshipEndCommand",
    "RecordRelationshipEndResult",
]
