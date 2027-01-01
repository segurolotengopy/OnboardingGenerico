"""Caso de uso: gestionar la cola de revisión humana.

Se construye a medida porque **ambas nubes abandonaron el HITL gestionado**
(A2I cerrado a clientes nuevos, Document AI HITL apagado el 16/01/2025,
Vertex AI Data Labeling el 03/10/2024). La asimetría desaparece: el mismo
código corre en AWS y en GCP.

Distinciones que el modelo mantiene a propósito:

- `PENDING_REVIEW` frente a `IN_REVIEW`: sin ellas no se puede medir tiempo de
  cola frente a tiempo de trabajo, ni detectar revisores que acaparan casos.
- El revisor **resuelve** y la saga se reanuda con un `ResumeToken`
  persistible, no con un callback abierto: en Cloud Workflows el callback
  tiene 12 h y un solo slot por endpoint.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..domain.enums import DecisionOutcome, EventType, SessionState
from ..domain.session import TERMINAL_STATES
from ..domain.value_objects import SessionId, TenantId
from ..errors import ConcurrencyError, DomainError, ValidationError
from ..observability import correlation_scope, get_logger
from ..ports.human_review import ReviewReason
from ..ports.saga import ResumeToken
from .pending_audit import PendingAudit, verified_session_chain
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.handle_manual_review")

#: Veredictos que un revisor humano puede emitir.
ALLOWED_REVIEW_OUTCOMES: frozenset[DecisionOutcome] = frozenset(
    {DecisionOutcome.APPROVED, DecisionOutcome.REJECTED, DecisionOutcome.INCONCLUSIVE}
)


@dataclass(frozen=True, slots=True)
class AssignCaseCommand:
    """Petición de asignación del siguiente caso de la cola."""

    tenant_id: str
    reviewer: str
    principal: str = "svc-reviewer"
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class ResolveCaseCommand:
    """Resolución emitida por un revisor humano."""

    tenant_id: str
    case_id: str
    reviewer: str
    outcome: str
    notes_digest: str = ""
    principal: str = "svc-reviewer"
    correlation_id: str | None = None
    resume_token: ResumeToken | None = None


@dataclass(frozen=True, slots=True)
class ReviewCaseView:
    """Vista del caso para el revisor. Lleva referencias, no copias de datos."""

    case_id: str
    session_id: str
    state: str
    priority: int
    reasons: tuple[str, ...]
    assigned_to: str | None
    sla_due_at: str | None
    artifact_urls: tuple[str, ...] = ()
    reason_details: tuple[ReviewReason, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "session_id": self.session_id,
            "state": self.state,
            "priority": self.priority,
            "reasons": list(self.reasons),
            "assigned_to": self.assigned_to,
            "sla_due_at": self.sla_due_at,
            "artifact_urls": list(self.artifact_urls),
            "reason_details": [reason.as_dict() for reason in self.reason_details],
        }


@dataclass(frozen=True, slots=True)
class ResolveCaseResult:
    """Resultado de cerrar un caso de revisión."""

    case_id: str
    session_id: str
    outcome: str
    session_state: str
    resumed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "session_id": self.session_id,
            "outcome": self.outcome,
            "session_state": self.session_state,
            "resumed": self.resumed,
        }


#: Estados en los que una sesión admite que un revisor la resuelva.
_REVIEWABLE_STATES: frozenset[SessionState] = frozenset(
    {SessionState.PENDING_REVIEW, SessionState.IN_REVIEW}
)


class HandleManualReview:
    """Asignación y resolución de casos de revisión humana."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def assign_next(self, command: AssignCaseCommand) -> ReviewCaseView | None:
        """Toma el siguiente caso por prioridad y SLA."""
        tenant_id = TenantId(command.tenant_id)
        with correlation_scope(correlation_id=command.correlation_id, tenant_id=tenant_id.value):
            self._c.authorization.assert_authorized(command.principal, tenant_id, "review:read")
            assert_tenant_operational(self._c, tenant_id)
            while True:
                case = self._c.human_review.next_case(tenant_id, command.reviewer)
                if case is None:
                    return None
                session_id = SessionId(case.session_id)
                session = self._c.sessions.find(tenant_id, session_id)
                if session is not None and session.state not in TERMINAL_STATES:
                    break
                # Un caso de una sesión cerrada no se entrega a nadie: se descarta.
                self._c.human_review.discard_case(tenant_id, case.case_id)
                _logger.warning("caso de una sesión cerrada descartado", case_id=case.case_id)

            if session.state in _REVIEWABLE_STATES:
                audit = PendingAudit(self._c.sessions, tenant_id, session_id)
                audit.append(
                    EventType.SESSION_STATE_CHANGED,
                    actor=command.reviewer,
                    attributes={
                        "previous_state": str(session.state),
                        "state": str(SessionState.IN_REVIEW),
                        "reason": "review_assigned",
                        "case_id": case.case_id,
                    },
                )
                try:
                    audit.commit(session.claim_for_review(), expected_version=session.version)
                except ConcurrencyError:
                    # La sesión cambió: no se entrega el caso. Vuelve a la cola solo si aún
                    # admite revisión; si no, se descarta para que nadie más lo reciba.
                    current = self._c.sessions.find(tenant_id, session_id)
                    with contextlib.suppress(DomainError, ConcurrencyError):
                        if current is not None and current.state in _REVIEWABLE_STATES:
                            self._c.human_review.release_case(tenant_id, case.case_id)
                        else:
                            self._c.human_review.discard_case(tenant_id, case.case_id)
                    raise

            # URLs prefirmadas de corta vida: el revisor mira, no descarga
            # copias permanentes de datos biométricos.
            urls = tuple(
                self._c.storage.presign_get(tenant_id, ref, ttl_seconds=300)
                for ref in case.artifacts
            )
            _logger.info(
                "caso asignado",
                case_id=case.case_id,
                priority=case.priority,
                reasons=list(case.reasons),
            )
            return ReviewCaseView(
                case_id=case.case_id,
                session_id=case.session_id,
                state=case.state,
                priority=case.priority,
                reasons=case.reasons,
                assigned_to=case.assigned_to,
                sla_due_at=case.sla_due_at.isoformat() if case.sla_due_at else None,
                artifact_urls=urls,
                reason_details=case.reason_details,
            )

    def resolve(self, command: ResolveCaseCommand) -> ResolveCaseResult:
        """Cierra el caso, decide la sesión y reanuda la saga."""
        tenant_id = TenantId(command.tenant_id)
        outcome = _coerce_outcome(command.outcome)
        with correlation_scope(correlation_id=command.correlation_id, tenant_id=tenant_id.value):
            self._c.authorization.assert_authorized(command.principal, tenant_id, "review:resolve")
            assert_tenant_operational(self._c, tenant_id)
            case = self._c.human_review.get_case(tenant_id, command.case_id)
            if case is None:
                raise DomainError("caso de revisión inexistente", case_id=command.case_id)
            session_id = SessionId(case.session_id)
            # La sesión se lee antes de comprobar el caso: lo que cambie después (una
            # asignación, una purga) hace fallar el guardado por versión.
            session = self._c.sessions.get(tenant_id, session_id)
            case = self._c.human_review.get_case(tenant_id, command.case_id)
            if case is None:
                raise ConcurrencyError("el caso se descartó mientras se resolvía")
            # Las mismas condiciones que exige el puerto se comprueban antes de guardar.
            if case.state == "RESOLVED":
                raise DomainError("el caso ya fue resuelto", case_id=command.case_id)
            if case.assigned_to != command.reviewer:
                raise DomainError(
                    "el caso no está asignado a este revisor", case_id=command.case_id
                )
            if session.state not in _REVIEWABLE_STATES:
                raise DomainError(
                    "la sesión ya no admite una resolución de revisión",
                    state=str(session.state),
                )

            # I8, igual que la decisión automática: con la cadena rota no se resuelve.
            verified_session_chain(self._c.sessions, tenant_id, session_id)

            read_version = session.version
            if session.state is SessionState.PENDING_REVIEW:
                session = session.transition_to(SessionState.IN_REVIEW)
            session = session.transition_to(SessionState.DECIDED).seal()
            audit = PendingAudit(self._c.sessions, tenant_id, session_id)
            audit.append(
                EventType.REVIEW_RESOLVED,
                actor=command.reviewer,
                attributes={
                    "case_id": command.case_id,
                    "outcome": str(outcome),
                    "notes_digest": command.notes_digest,
                },
            )
            # Primero el guardado con versión: quien pierde la carrera no escribe nada.
            audit.commit(session, expected_version=read_version)
            try:
                self._c.human_review.resolve(
                    tenant_id,
                    command.case_id,
                    outcome=outcome,
                    reviewer=command.reviewer,
                    notes_digest=command.notes_digest,
                )
            except (ConcurrencyError, DomainError) as exc:
                # La asignación cambió después de guardar. La decisión ya es la única válida:
                # el caso se cierra por su identificador para que nadie más lo reciba.
                _logger.warning(
                    "caso descartado tras la decisión", case_id=command.case_id, code=exc.code
                )
                self._c.human_review.discard_case(tenant_id, command.case_id)
            except Exception as exc:
                # Fallo técnico. La decisión ya consta: el caso queda abierto y no admite otra.
                _logger.warning(
                    "decisión guardada con el caso sin cerrar",
                    case_id=command.case_id,
                    code=str(getattr(exc, "code", type(exc).__name__)),
                )

            resumed = False
            token = command.resume_token
            if token is not None:
                self._c.saga.resume(token, {"outcome": str(outcome), "case_id": command.case_id})
                resumed = True

            self._c.telemetry.increment("reviews_resolved", dimensions={"outcome": str(outcome)})
            return ResolveCaseResult(
                case_id=command.case_id,
                session_id=case.session_id,
                outcome=str(outcome),
                session_state=str(session.state),
                resumed=resumed,
            )

    def queue_depth(self, tenant_id: str) -> dict[str, int]:
        """Conteo por estado, base de la métrica de cola y de la alerta de SLA."""
        return dict(self._c.human_review.pending_count(TenantId(tenant_id)))


def _coerce_outcome(value: str) -> DecisionOutcome:
    try:
        outcome = DecisionOutcome(value.strip().upper())
    except ValueError as exc:
        allowed = ", ".join(sorted(o.value for o in ALLOWED_REVIEW_OUTCOMES))
        raise ValidationError(
            f"veredicto de revisión desconocido '{value}'; admitidos: {allowed}", field="outcome"
        ) from exc
    if outcome not in ALLOWED_REVIEW_OUTCOMES:
        allowed = ", ".join(sorted(o.value for o in ALLOWED_REVIEW_OUTCOMES))
        raise ValidationError(
            f"un revisor no puede emitir '{outcome}'; admitidos: {allowed}", field="outcome"
        )
    return outcome


__all__ = [
    "ALLOWED_REVIEW_OUTCOMES",
    "AssignCaseCommand",
    "HandleManualReview",
    "ResolveCaseCommand",
    "ResolveCaseResult",
    "ReviewCaseView",
]
