"""Caso de uso: vencer las altas abandonadas de un inquilino.

Una sesión que no llegó a decidirse antes de su fecha de vencimiento pasa a `EXPIRED`
(doc 03 §3); a partir de ahí la purga la trata como sesión incompleta. Sin este barrido,
un alta abandonada no se purgaría nunca. Está pensado para un disparador programado y se
puede repetir sin efecto: lo ya vencido deja de estar en los estados que se revisan.

Vence también una captura completa cuya decisión no se pidió: el comercio debe pedirla
dentro del plazo de la sesión.

Un trámite trabado sin decisión (en proceso, en revisión humana o fallido) no vence por la
fecha de la sesión: vence cuando pasa `STALLED_AFTER` sin movimiento, contado desde el
último evento de auditoría o, si no hay, desde la creación. No cierra el caso de revisión:
la asignación descarta los de sesiones cerradas y la purga borra el resto.

No toca los expedientes decididos ni las sesiones terminales.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from ..domain.enums import EventType, SessionState
from ..domain.session import (
    EXPIRABLE_STATES,
    STALLED_AFTER,
    STALLED_STATES,
    OnboardingSession,
)
from ..domain.value_objects import TenantId, utc_now
from ..errors import ConcurrencyError, ConfigurationError, OnboardingError, ValidationError
from ..observability import correlation_scope, get_logger
from .pending_audit import PendingAudit
from .session_scan import SessionScan

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.expire_stale_sessions")

#: Tope de sesiones que una corrida intenta vencer.
DEFAULT_MAX_SESSIONS: Final[int] = 500

#: Una de cada `STALLED_RESERVE_DIVISOR` del tope queda reservada para las trabadas, para que las
#: vencidas no las dejen sin cupo. Lo que no usen vuelve a las vencidas.
STALLED_RESERVE_DIVISOR: Final[int] = 5

#: Mínimo de sesiones que se leen por estado. El puerto ordena por fecha de creación y no filtra
#: por vencimiento: una ventana igual al tope podría llenarse de sesiones todavía vigentes.
SCAN_WINDOW: Final[int] = 500

#: Tope de trabadas que se leen por comercio, sumando sus estados. Cada una cuesta lecturas y los
#: comercios se barren uno tras otro: sin tope, uno con muchas sesiones antiguas agota el tiempo del
#: trabajo y deja sin vencer las suyas y las de los demás. La corrida siguiente continúa donde
#: quedó esta: las antiguas con movimiento reciente no ocultan a una trabada para siempre.
STALLED_SCAN_LIMIT: Final[int] = 5000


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
    #: Algún estado llenó su cupo de lectura: la corrida siguiente continúa donde quedó.
    scan_limit_reached: bool = False
    #: La corrida venció tantas como su tope (contando las cambiadas): pueden quedar más.
    max_sessions_reached: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "sessions_expired": list(self.sessions_expired),
            "expired_count": len(self.sessions_expired),
            "skipped_changed": list(self.skipped_changed),
            "skipped_count": len(self.skipped_changed),
            "scan_limit_reached": self.scan_limit_reached,
            "max_sessions_reached": self.max_sessions_reached,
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
    """Pasa a `EXPIRED` las sesiones sin decidir que vencieron o quedaron trabadas."""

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
            now = utc_now()
            full: list[SessionState] = []
            for session, reason in self._candidates(tenant_id, command.max_sessions, now, full):
                audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
                audit.append(
                    EventType.SESSION_STATE_CHANGED,
                    actor=command.principal,
                    attributes={
                        "previous_state": str(session.state),
                        "state": str(SessionState.EXPIRED),
                        "reason": reason,
                    },
                )
                try:
                    audit.commit(
                        session.expire_stalled(now)
                        if reason == "stalled"
                        else session.transition_to(SessionState.EXPIRED),
                        expected_version=session.version,
                    )
                except ConcurrencyError:
                    _logger.warning("la sesión cambió durante el barrido: no se vence ahora")
                    changed.append(session.session_id.value)
                    continue
                expired.append(session.session_id.value)

            if full:
                _logger.warning(
                    "tope de lectura de trámites trabados alcanzado",
                    tenant=tenant_id.value,
                    scan_limit=STALLED_SCAN_LIMIT,
                    full_states=len(full),
                    expired_count=len(expired),
                )
            # Las cambiadas también ocuparon cupo.
            capped = len(expired) + len(changed) >= command.max_sessions
            if capped:
                _logger.warning(
                    "tope de sesiones por corrida alcanzado",
                    tenant=tenant_id.value,
                    max_sessions=command.max_sessions,
                )
            self._c.telemetry.increment("sessions_expired", value=len(expired))
            return ExpireStaleSessionsResult(
                tenant_id=tenant_id.value,
                sessions_expired=tuple(expired),
                skipped_changed=tuple(changed),
                scan_limit_reached=bool(full),
                max_sessions_reached=capped,
            )

    def _candidates(
        self, tenant_id: TenantId, limit: int, now: datetime, full: list[SessionState]
    ) -> Iterator[tuple[OnboardingSession, str]]:
        """Vencidas y trabadas con su motivo, hasta `limit` entre los dos grupos.

        Primero las vencidas por fecha, de la que venció antes a la que venció después, sin usar
        el cupo reservado. Con el cupo restante, las trabadas, por estado y fecha de creación, desde
        donde quedó la corrida anterior (`SessionScan`); se entregan a medida que se encuentran,
        así un corte por tiempo conserva lo avanzado. Lo que las trabadas no usen vuelve a las
        vencidas.

        Las lecturas de trabadas no pasan de `STALLED_SCAN_LIMIT`: cada estado recibe una parte
        igual de lo que queda, y lo que no usa pasa a los siguientes. Los estados que llenan su
        parte se agregan a `full`.
        """
        window = max(limit, SCAN_WINDOW)
        due: list[tuple[datetime, OnboardingSession]] = [
            (session.expires_at or now, session)
            for state in sorted(EXPIRABLE_STATES)
            for session in self._c.sessions.list_by_state(tenant_id, state, limit=window)
            if session.is_overdue(now=now)
        ]
        due.sort(key=lambda entry: entry[0])
        first = due[: limit - limit // STALLED_RESERVE_DIVISOR]
        for _, session in first:
            yield session, "ttl_expired"

        remaining = limit - len(first)
        budget = STALLED_SCAN_LIMIT
        states = sorted(STALLED_STATES)
        scan = SessionScan(self._c, tenant_id, "stalled")

        def stalled(session: OnboardingSession) -> bool:
            return session.is_stalled(self._last_movement(tenant_id, session), now=now)

        for position, state in enumerate(states):
            if remaining <= 0:
                break
            scan.reads_capped = False  # la marca se acumula: aquí interesa la de este estado
            for session in scan.walk(
                state,
                read_limit=budget // (len(states) - position),
                take_limit=remaining,
                # Quien se creó hace menos del plazo no puede llevar tanto sin movimiento.
                older_than=now - STALLED_AFTER,
                keep=stalled,
            ):
                yield session, "stalled"
                remaining -= 1
            budget -= scan.read
            if scan.reads_capped:
                full.append(state)

        for _, session in due[len(first) : len(first) + remaining]:
            yield session, "ttl_expired"

    def _last_movement(self, tenant_id: TenantId, session: OnboardingSession) -> datetime:
        trail = self._c.sessions.audit_trail(tenant_id, session.session_id)
        return max((session.created_at, *(event.occurred_at for event in trail)))


__all__ = [
    "DEFAULT_MAX_SESSIONS",
    "ExpireStaleSessions",
    "ExpireStaleSessionsCommand",
    "ExpireStaleSessionsResult",
    "ExpiryIncompleteError",
    "expire_tenants",
    "sweep_tenants",
]
