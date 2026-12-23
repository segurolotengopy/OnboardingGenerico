"""Caso de uso: vencer las altas abandonadas de un inquilino.

Una sesión que no llegó a decidirse antes de su fecha de vencimiento pasa a `EXPIRED`
(doc 03 §3); a partir de ahí la purga la trata como sesión incompleta. Sin este barrido,
un alta abandonada no se purgaría nunca. Está pensado para un disparador programado y se
puede repetir sin efecto: lo ya vencido deja de estar en los estados que se revisan.

Vence también una captura completa cuya decisión no se pidió: el comercio debe pedirla
dentro del plazo de la sesión.

No toca las sesiones en revisión, bloqueadas ni terminales.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from ..domain.enums import EventType, SessionState
from ..domain.session import EXPIRABLE_STATES, OnboardingSession
from ..domain.value_objects import TenantId, utc_now
from ..errors import ConcurrencyError, ConfigurationError, OnboardingError, ValidationError
from ..observability import correlation_scope, get_logger
from .pending_audit import PendingAudit

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.expire_stale_sessions")

#: Tope de sesiones que una corrida intenta vencer.
DEFAULT_MAX_SESSIONS: Final[int] = 500

#: Mínimo de sesiones que se leen por estado. El puerto ordena por fecha de creación y no filtra
#: por vencimiento: una ventana igual al tope podría llenarse de sesiones todavía vigentes.
SCAN_WINDOW: Final[int] = 500


@dataclass(frozen=True, slots=True)
class ExpireStaleSessionsCommand:
    """Petición de barrido de un inquilino."""

    tenant_id: str
    principal: str = "svc-gdpr"
    correlation_id: str | None = None
    max_sessions: int = DEFAULT_MAX_SESSIONS


@dataclass(frozen=True, slots=True)
class ExpireStaleSessionsResult:
    """Resultado del barrido: identificadores y conteos, sin datos personales."""

    tenant_id: str
    sessions_expired: tuple[str, ...]
    #: Sesiones que otra petición cambió durante el barrido; la siguiente corrida las revisa.
    skipped_changed: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "sessions_expired": list(self.sessions_expired),
            "expired_count": len(self.sessions_expired),
            "skipped_changed": list(self.skipped_changed),
            "skipped_count": len(self.skipped_changed),
        }


class ExpiryIncompleteError(OnboardingError):
    """Quedó algún inquilino sin barrer: el trabajo debe contar como fallido."""

    code = "OG_EXPIRY_INCOMPLETE"


def sweep_tenants(requested: str | None, configured: tuple[str, ...]) -> tuple[str, ...]:
    """Inquilinos que barre un evento: uno configurado, o todos los configurados."""
    if not configured:
        raise ConfigurationError("OG_TENANT_IDS está vacía", variable="OG_TENANT_IDS")
    if requested is None:
        return configured
    if requested not in configured:
        # No se registra el valor recibido: viene de fuera y puede contener cualquier cosa.
        _logger.warning("barrido de vencimiento rechazado: inquilino no configurado")
        raise ValidationError("el inquilino no está configurado", field="tenant_id")
    return (requested,)


def expire_tenants(container: Container, tenants: tuple[str, ...]) -> list[dict[str, Any]]:
    """Barre cada inquilino; un fallo no detiene a los demás y se informa al final."""
    results: list[dict[str, Any]] = []
    failed = 0
    for tenant in tenants:
        try:
            outcome = ExpireStaleSessions(container).execute(
                ExpireStaleSessionsCommand(tenant_id=tenant)
            )
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            _logger.error("barrido de vencimiento sin completar", code=code, tenant=tenant)
            failed += 1
            continue
        results.append(outcome.as_dict())
        _logger.info(
            "barrido de vencimiento",
            tenant=tenant,
            expired_count=len(outcome.sessions_expired),
            skipped_count=len(outcome.skipped_changed),
        )
    if failed:
        raise ExpiryIncompleteError(
            f"barrido de vencimiento incompleto: {failed} de {len(tenants)} inquilinos"
        )
    return results


class ExpireStaleSessions:
    """Pasa a `EXPIRED` las sesiones sin decidir cuya fecha de vencimiento ya pasó."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: ExpireStaleSessionsCommand) -> ExpireStaleSessionsResult:
        tenant_id = TenantId(command.tenant_id)
        with correlation_scope(correlation_id=command.correlation_id, tenant_id=tenant_id.value):
            # Es parte del ciclo de retención: usa el mismo permiso que la purga.
            self._c.authorization.assert_authorized(command.principal, tenant_id, "tenant:purge")
            if command.max_sessions <= 0:
                raise ValidationError("el tope debe ser positivo", field="max_sessions")

            expired: list[str] = []
            changed: list[str] = []
            for session in self._candidates(tenant_id, command.max_sessions):
                audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
                audit.append(
                    EventType.SESSION_STATE_CHANGED,
                    actor=command.principal,
                    attributes={
                        "previous_state": str(session.state),
                        "state": str(SessionState.EXPIRED),
                        "reason": "ttl_expired",
                    },
                )
                try:
                    audit.commit(
                        session.transition_to(SessionState.EXPIRED),
                        expected_version=session.version,
                    )
                except ConcurrencyError:
                    _logger.warning("la sesión cambió durante el barrido: no se vence ahora")
                    changed.append(session.session_id.value)
                    continue
                expired.append(session.session_id.value)

            self._c.telemetry.increment("sessions_expired", value=len(expired))
            return ExpireStaleSessionsResult(
                tenant_id=tenant_id.value,
                sessions_expired=tuple(expired),
                skipped_changed=tuple(changed),
            )

    def _candidates(self, tenant_id: TenantId, limit: int) -> list[OnboardingSession]:
        """Vencidas de los tres estados, de la que venció antes a la que venció después."""
        now = utc_now()
        overdue = [
            session
            for state in sorted(EXPIRABLE_STATES)
            for session in self._c.sessions.list_by_state(
                tenant_id, state, limit=max(limit, SCAN_WINDOW)
            )
            if session.is_overdue(now=now)
        ]
        overdue.sort(key=lambda s: s.expires_at or now)
        return overdue[:limit]


__all__ = [
    "DEFAULT_MAX_SESSIONS",
    "ExpireStaleSessions",
    "ExpireStaleSessionsCommand",
    "ExpireStaleSessionsResult",
    "ExpiryIncompleteError",
    "expire_tenants",
    "sweep_tenants",
]
