"""Caso de uso: emitir la decisión de la sesión.

Puntos con consecuencias legales, no solo técnicas:

- El **emisor** lo fija la configuración del tenant. Con `SIGNALS_ONLY` el
  middleware entrega señales y evidencias y **no** hay campo de veredicto: es
  obligatorio en Bolivia por el art. 32(II) del Instructivo UIF.
- Solo hay **una decisión por sesión** (invariante I5). Una segunda exige una
  sesión de re-verificación, no una sobrescritura.
- La decisión se sella con el **manifiesto de evidencias**, que es el hash de
  la cadena de auditoría completa. Sin él, la decisión no es reproducible.
- `DECIDED` cierra el proceso; `RETAINED` abre la custodia legal, con
  controles distintos: solo lectura, acceso auditado y sin uso analítico.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from ..domain.decision import (
    REASON_DOC_INCOHERENT,
    Decision,
    DecisionEngine,
    DecisionThresholds,
)
from ..domain.enums import (
    Capability,
    DecisionIssuer,
    DecisionOutcome,
    DecisionSource,
    EventType,
    EvidenceKind,
    ReviewField,
    SessionState,
    Verdict,
)
from ..domain.events import AuditChain
from ..domain.session import EXECUTABLE_CAPABILITIES, OnboardingSession
from ..domain.value_objects import SessionId, TenantId
from ..errors import DomainError
from ..observability import correlation_scope, get_logger
from ..ports.events_bus import IntegrationEvent
from ..ports.human_review import ReviewReason
from .pending_audit import PendingAudit, verified_session_chain
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.resolve_decision")

#: Margen para que termine la evaluación de una prueba de vida recién consumida.
LIVENESS_EVALUATION_GRACE: Final[timedelta] = timedelta(seconds=120)


@dataclass(frozen=True, slots=True)
class ResolveDecisionCommand:
    """Petición de resolución de la sesión."""

    tenant_id: str
    session_id: str
    principal: str = "svc-orchestrator"
    correlation_id: str | None = None
    seal: bool = True


@dataclass(frozen=True, slots=True)
class ResolveDecisionResult:
    """Decisión emitida, con sus razones auditables."""

    session_id: str
    state: str
    outcome: str
    issuer: str
    risk_level: str
    reasons: tuple[Mapping[str, Any], ...]
    evidence_manifest: str
    review_case_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state,
            "outcome": self.outcome,
            "issuer": self.issuer,
            "risk_level": self.risk_level,
            "reasons": [dict(r) for r in self.reasons],
            "evidence_manifest": self.evidence_manifest,
            "review_case_id": self.review_case_id,
        }


class ResolveDecision:
    """Agrega evidencias, emite la decisión y sella el expediente."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: ResolveDecisionCommand) -> ResolveDecisionResult:
        tenant_id = TenantId(command.tenant_id)
        session_id = SessionId(command.session_id)
        with correlation_scope(
            correlation_id=command.correlation_id,
            tenant_id=tenant_id.value,
            session_id=session_id.value,
        ):
            self._c.authorization.assert_authorized(command.principal, tenant_id, "session:decide")
            assert_tenant_operational(self._c, tenant_id)
            session = self._c.sessions.get(tenant_id, session_id)
            self._assert_single_decision(session)
            self._assert_not_in_review(session)
            self._assert_alive(session)
            self._assert_no_open_steps(session)
            self._assert_not_evaluating(session)
            read_version = session.version

            tenant_thresholds = DecisionThresholds.from_mapping(
                self._c.config.get_thresholds(tenant_id)
            )
            # Los umbrales globales son el piso: el inquilino puede exigir más, nunca menos.
            thresholds = dataclasses.replace(
                tenant_thresholds,
                liveness_min=max(
                    self._c.settings.liveness_min_score, tenant_thresholds.liveness_min
                ),
                face_match_min=max(
                    self._c.settings.face_match_min_similarity, tenant_thresholds.face_match_min
                ),
                face_match_grey_band_low=max(
                    self._c.settings.face_match_grey_band_low,
                    tenant_thresholds.face_match_grey_band_low,
                ),
            )
            engine = DecisionEngine(
                thresholds,
                issuer=self._c.config.get_decision_issuer(tenant_id),
                required_kinds=_required_kinds(
                    session, require_mrz=thresholds.require_mrz is not False
                ),
                # El interruptor se consulta también al decidir: apagarlo alcanza a las altas
                # abiertas que ya superaron el cotejo.
                confirm_face_pass=not self._c.settings.document_face_auto_match,
                # Defensa en profundidad del validador: un control que nadie ejecuta no se
                # aprueba solo. No traba la sesión: va a revisión.
                unexecuted_capabilities=[
                    step.capability
                    for step in session.steps
                    if not step.is_terminal and step.capability not in EXECUTABLE_CAPABILITIES
                ],
            )
            # I8: si la cadena está rota o le falta el inicio, no se decide.
            chain = verified_session_chain(self._c.sessions, tenant_id, session_id)

            decision = engine.evaluate(
                session.evidences,
                decided_by=command.principal,
                source=DecisionSource.AUTOMATED_POLICY,
                evidence_manifest=chain.manifest(),
            )

            audit = PendingAudit(self._c.sessions, tenant_id, session_id)
            session, review_case_id = self._apply(session, decision, command, audit)
            # Sesión y auditoría se guardan como un solo acto: sin eventos huérfanos ni
            # decisión sin constancia.
            try:
                chain = audit.commit(session, expected_version=read_version)
            except Exception:
                if review_case_id is not None:
                    self._discard_orphan_case(tenant_id, session_id, review_case_id)
                raise
            self._publish(tenant_id, session, decision, chain)

            self._c.telemetry.increment(
                "decisions_issued",
                dimensions={"outcome": str(decision.outcome), "risk": str(decision.risk_level)},
            )
            _logger.info(
                "decisión emitida",
                outcome=str(decision.outcome),
                issuer=str(decision.issuer),
                reason_codes=list(decision.reason_codes),
                risk_level=str(decision.risk_level),
            )

            return ResolveDecisionResult(
                session_id=session_id.value,
                state=str(session.state),
                outcome=str(decision.outcome),
                issuer=str(decision.issuer),
                risk_level=str(decision.risk_level),
                reasons=tuple(r.as_dict() for r in decision.reasons),
                evidence_manifest=decision.evidence_manifest,
                review_case_id=review_case_id,
            )

    # -- Auxiliares --------------------------------------------------------

    @staticmethod
    def _assert_single_decision(session: OnboardingSession) -> None:
        if session.state in {
            SessionState.DECIDED,
            SessionState.RETAINED,
            SessionState.BLOCKED,
            SessionState.PURGED,
        }:
            raise DomainError(
                "la sesión ya tiene decisión; una segunda exige una sesión de re-verificación "
                "(invariante I5)",
                state=str(session.state),
            )

    @staticmethod
    def _assert_alive(session: OnboardingSession) -> None:
        """Una sesión vencida, abandonada o cancelada no se decide: su salida es la purga."""
        if session.state in {
            SessionState.EXPIRED,
            SessionState.ABANDONED,
            SessionState.CANCELLED,
        }:
            raise DomainError(
                "la sesión se cerró sin decisión: hay que iniciar un onboarding nuevo",
                state=str(session.state),
            )
        session.assert_not_expired()

    @staticmethod
    def _assert_not_in_review(session: OnboardingSession) -> None:
        """Con un caso de revisión, solo la resolución del revisor decide la sesión."""
        if session.state in {SessionState.PENDING_REVIEW, SessionState.IN_REVIEW}:
            raise DomainError(
                "la sesión espera la revisión humana: la decide el revisor",
                state=str(session.state),
            )

    @staticmethod
    def _assert_no_open_steps(session: OnboardingSession) -> None:
        """Exige cerrar los pasos requeridos que la persona todavía puede completar.

        Los que ya no pueden completarse (dependencia dudosa o fallida, prueba de vida
        perdida) no bloquean: la decisión sigue y deriva a revisión humana.
        """
        open_steps = list(session.reachable_required_steps())
        if open_steps:
            raise DomainError(
                "no se puede decidir: quedan pasos requeridos sin cerrar",
                open_steps=open_steps,
                state=str(session.state),
            )

    @staticmethod
    def _assert_not_evaluating(session: OnboardingSession) -> None:
        """No decide mientras la prueba de vida recién consumida se está evaluando."""
        if session.is_liveness_being_evaluated(within=LIVENESS_EVALUATION_GRACE):
            raise DomainError(
                "no se puede decidir todavía: la prueba de vida se está evaluando",
                state=str(session.state),
            )

    def _apply(
        self,
        session: OnboardingSession,
        decision: Decision,
        command: ResolveDecisionCommand,
        audit: PendingAudit,
    ) -> tuple[OnboardingSession, str | None]:
        if session.state in {SessionState.CREATED, SessionState.COLLECTING}:
            session = session.transition_to(SessionState.PROCESSING)

        needs_review = _needs_review(decision)
        review_case_id: str | None = None

        if needs_review and session.state is SessionState.PROCESSING:
            session = session.transition_to(SessionState.PENDING_REVIEW)
            details = _review_reasons(decision)
            case = self._c.human_review.open_case(
                session.tenant_id,
                session.session_id,
                reasons=decision.reason_codes,
                reason_details=details,
                priority=_priority(decision),
                # Referencias, nunca binarios: sin ellas el revisor decide a ciegas.
                artifacts=tuple(artifact.ref for artifact in session.artifacts),
            )
            review_case_id = case.case_id
            audit.append(
                EventType.REVIEW_OPENED,
                actor=command.principal,
                attributes={
                    "case_id": case.case_id,
                    "reasons": list(decision.reason_codes),
                    "reason_details": [reason.as_dict() for reason in details],
                },
            )
            return session, review_case_id

        if session.state in {SessionState.PROCESSING, SessionState.IN_REVIEW, SessionState.FAILED}:
            session = session.transition_to(SessionState.DECIDED)

        audit.append(
            EventType.DECISION_ISSUED,
            actor=command.principal,
            attributes={
                "outcome": str(decision.outcome),
                "issuer": str(decision.issuer),
                "risk_level": str(decision.risk_level),
                "reason_codes": list(decision.reason_codes),
                "evidence_manifest": decision.evidence_manifest,
            },
        )
        if command.seal and session.state is SessionState.DECIDED:
            session = session.seal()
            audit.append(
                EventType.RETENTION_APPLIED,
                actor=command.principal,
                attributes={"retention_state": str(SessionState.RETAINED)},
            )
        return session, review_case_id

    def _discard_orphan_case(
        self, tenant_id: TenantId, session_id: SessionId, case_id: str
    ) -> None:
        """Descarta el caso que abrió esta ejecución si su decisión no llegó a guardarse.

        Sin esto, una purga simultánea dejaría un caso con el identificador de la sesión y los
        motivos. Si la auditoría ya registra el caso, el guardado sí ocurrió aunque haya
        informado un error: se conserva. Un fallo aquí no tapa el error original.
        """
        try:
            trail = self._c.sessions.audit_trail(tenant_id, session_id)
            if any(event.attributes.get("case_id") == case_id for event in trail):
                return
            self._c.human_review.discard_case(tenant_id, case_id)
        except Exception as exc:
            _logger.error(
                "no se pudo descartar el caso de revisión huérfano",
                code=str(getattr(exc, "code", type(exc).__name__)),
            )

    def _publish(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        decision: Decision,
        chain: AuditChain,
    ) -> None:
        head = chain.head
        self._c.events.publish(
            IntegrationEvent(
                event_id=head.event_id if head else session.session_id.value,
                event_type="og.session.decided",
                tenant_id=tenant_id.value,
                session_id=session.session_id.value,
                sequence=head.sequence if head else 0,
                occurred_at=(head.occurred_at.isoformat() if head else ""),
                payload={
                    "outcome": str(decision.outcome),
                    "issuer": str(decision.issuer),
                    "risk_level": str(decision.risk_level),
                    "reason_codes": list(decision.reason_codes),
                    "state": str(session.state),
                },
            )
        )


def _required_kinds(session: OnboardingSession, *, require_mrz: bool) -> tuple[EvidenceKind, ...]:
    """Evidencias sin las cuales la sesión nunca se aprueba sola.

    Una prueba de vida abandonada, o un flujo con comparación facial y sin liveness, no deja la
    evidencia que el flujo prometía: el vacío no puede leerse como «nada que objetar».

    Lo mismo vale para la MRZ de un flujo que declara ese paso (aunque sea opcional), salvo que
    el inquilino apague `require_mrz`. Con la MRZ leída, la validación cruzada declarada se
    exige siempre: la opción solo perdona la MRZ ausente.
    """
    has_liveness = any(s.capability is Capability.BIOMETRICS_LIVENESS for s in session.steps)
    has_face_match = any(s.capability is Capability.BIOMETRICS_FACEMATCH for s in session.steps)
    required: list[EvidenceKind] = []
    if has_liveness or has_face_match:
        required.append(EvidenceKind.LIVENESS)
    liveness_rejected = any(
        e.kind is EvidenceKind.LIVENESS and e.verdict is Verdict.FAIL for e in session.evidences
    )
    # Si el liveness se rechazó, la comparación se omite a propósito: no es evidencia faltante.
    if has_face_match and not liveness_rejected:
        required.append(EvidenceKind.FACE_MATCH)
    capabilities = {s.capability for s in session.steps}
    if require_mrz and Capability.MRZ_PARSE in capabilities:
        required.append(EvidenceKind.MRZ)
    if Capability.VALIDATION_CROSSFIELD in capabilities and any(
        e.kind is EvidenceKind.MRZ for e in session.evidences
    ):
        required.append(EvidenceKind.CROSS_FIELD)
    return tuple(required)


def _needs_review(decision: Decision) -> bool:
    """`True` si hay que derivar a revisión humana.

    Con `SIGNALS_ONLY` el veredicto de salida no es `MANUAL_REVIEW`, pero las
    razones sí lo indican: la derivación depende de las señales, no de la
    etiqueta final.
    """
    if decision.outcome is DecisionOutcome.MANUAL_REVIEW:
        return True
    if decision.issuer is not DecisionIssuer.SIGNALS_ONLY:
        return False
    from ..domain.decision import (
        REASON_AML_HIT,
        REASON_FACE_GREY_BAND,
        REASON_FACE_PARTIAL_MATCH,
        REASON_FACE_PORTRAIT_IMPLAUSIBLE_SIZE,
        REASON_FACE_PORTRAIT_NO_GEOMETRY,
        REASON_FACE_PORTRAIT_NOT_FOUND,
        REASON_FACE_PORTRAIT_OUTSIDE,
        REASON_FACE_PORTRAIT_UNCONFIRMED,
        REASON_FORGERY_SUSPECTED,
        REASON_INCONCLUSIVE_STEP,
        REASON_MISSING_EVIDENCE,
        REASON_MRZ_CHECK_DIGIT,
        REASON_OCR_LOW_CONFIDENCE,
        REASON_REGISTRY_MISMATCH,
        REASON_STEP_NOT_EXECUTED,
    )

    review_codes = {
        REASON_AML_HIT,
        REASON_DOC_INCOHERENT,
        REASON_FACE_GREY_BAND,
        REASON_FACE_PARTIAL_MATCH,
        REASON_FACE_PORTRAIT_IMPLAUSIBLE_SIZE,
        REASON_FACE_PORTRAIT_NO_GEOMETRY,
        REASON_FACE_PORTRAIT_NOT_FOUND,
        REASON_FACE_PORTRAIT_OUTSIDE,
        REASON_FACE_PORTRAIT_UNCONFIRMED,
        REASON_FORGERY_SUSPECTED,
        REASON_INCONCLUSIVE_STEP,
        REASON_MISSING_EVIDENCE,
        REASON_MRZ_CHECK_DIGIT,
        REASON_OCR_LOW_CONFIDENCE,
        REASON_REGISTRY_MISMATCH,
        REASON_STEP_NOT_EXECUTED,
    }
    return bool(set(decision.reason_codes) & review_codes)


def _review_reasons(decision: Decision) -> tuple[ReviewReason, ...]:
    """Lo que ve el revisor de cada motivo, sin repetidos y en el orden de las razones.

    Solo una incoherencia del documento señala un campo, y solo el número: el `field_name` de
    las demás razones (por ejemplo, el peor campo del OCR) no se copia.
    """
    return tuple(
        dict.fromkeys(
            ReviewReason(
                code=reason.code,
                kind=reason.kind,
                capability=reason.capability,
                field_name=(
                    ReviewField.DOCUMENT_NUMBER
                    if reason.code == REASON_DOC_INCOHERENT
                    and reason.field_name == ReviewField.DOCUMENT_NUMBER
                    else None
                ),
            )
            for reason in decision.reasons
        )
    )


def _priority(decision: Decision) -> int:
    """Prioridad del caso de revisión según el riesgo agregado."""
    from ..domain.enums import RiskLevel

    return {RiskLevel.LOW: 30, RiskLevel.MEDIUM: 50, RiskLevel.HIGH: 80, RiskLevel.PROHIBITED: 99}[
        decision.risk_level
    ]


__all__ = ["ResolveDecision", "ResolveDecisionCommand", "ResolveDecisionResult"]
