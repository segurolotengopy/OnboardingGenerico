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
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, cast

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
    from ..ports.repository import SessionPosition, SessionRepository

_logger = get_logger("application.expire_stale_sessions")

#: Tope de sesiones que una corrida intenta vencer.
DEFAULT_MAX_SESSIONS: Final[int] = 500

#: Una de cada `STALLED_RESERVE_DIVISOR` del tope queda reservada para las trabadas, para que las
#: vencidas no las dejen sin cupo. Lo que no usen vuelve a las vencidas.
STALLED_RESERVE_DIVISOR: Final[int] = 5

#: Mínimo de altas por vencer que se leen por estado. El puerto ordena por fecha de creación y no
#: filtra por vencimiento: una ventana igual al tope podría llenarse de sesiones todavía vigentes.
#: Se lee siempre la cabeza del listado y, si se llena, una ventana más que rota entre corridas
#: (`SessionScan`): una vencida detrás de las vigentes se alcanza en un número finito de corridas.
SCAN_WINDOW: Final[int] = 500

#: Tope de trabadas que se leen por comercio, sumando sus estados. Cada una cuesta lecturas y los
#: comercios se barren uno tras otro: sin tope, uno con muchas sesiones antiguas agota el tiempo del
#: trabajo y deja sin vencer las suyas y las de los demás. La corrida siguiente continúa donde
#: quedó esta: las antiguas con movimiento reciente no ocultan a una trabada para siempre.
STALLED_SCAN_LIMIT: Final[int] = 5000

#: Lo que puede lanzar la decodificación de un registro corrupto (códec y adaptadores). No es
#: `Exception`: los errores del almacén y `TenantIsolationError` tienen que propagarse.
_UNREADABLE_RECORD_ERRORS: Final[tuple[type[Exception], ...]] = (
    ValidationError,  # esquema desconocido, campo ausente o fecha sin zona horaria
    ValueError,  # estado desconocido, fecha mal escrita o JSON inválido
    TypeError,  # campo nulo o de otro tipo
    AttributeError,  # el agregado o una de sus partes no es un objeto
    KeyError,  # el ítem de DynamoDB no tiene agregado
    OverflowError,  # número infinito o desmedido
    RecursionError,  # JSON anidado en exceso
)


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
    #: Algún estado llenó su cupo de lectura, de trabadas o de altas por vencer: la corrida
    #: siguiente continúa donde quedó. Puede salir verdadera sin que falte nada.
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


class _UnreadableRecordError(Exception):
    """La rotación no pudo leer un registro. Lleva solo un código: el texto puede citar el valor."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _RotationSessions:
    """Lecturas de la rotación de vencidas: traduce el registro ilegible, y nada más."""

    __slots__ = ("_sessions",)

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def list_by_state(
        self,
        tenant_id: TenantId,
        state: SessionState,
        *,
        limit: int = 50,
        older_than: datetime | None = None,
        after: SessionPosition | None = None,
    ) -> tuple[OnboardingSession, ...]:
        try:
            return self._sessions.list_by_state(
                tenant_id, state, limit=limit, older_than=older_than, after=after
            )
        except _UNREADABLE_RECORD_ERRORS as exc:
            code = exc.code if isinstance(exc, OnboardingError) else type(exc).__name__
            raise _UnreadableRecordError(code) from None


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
            crowded: list[SessionState] = []
            candidates = self._candidates(tenant_id, command.max_sessions, now, full, crowded)
            for session, reason in candidates:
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
            if crowded:
                _logger.warning(
                    "tope de lectura de altas por vencer alcanzado",
                    tenant=tenant_id.value,
                    scan_window=max(command.max_sessions, SCAN_WINDOW),
                    full_states=len(crowded),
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
                scan_limit_reached=bool(full or crowded),
                max_sessions_reached=capped,
            )

    def _overdue(
        self, tenant_id: TenantId, limit: int, now: datetime, crowded: list[SessionState]
    ) -> list[tuple[datetime, OnboardingSession]]:
        """Altas vencidas con su fecha, de la que venció antes a la que venció después.

        Por estado lee la cabeza del listado, donde suele estar lo vencido, y, si se llena, otra
        ventana que continúa donde quedó la anterior. La primera corrida con un cursor nuevo vuelve
        a leer la cabeza. Los estados que llenan también esa ventana se agregan a `crowded`.

        Un registro ilegible en la cabeza hace fallar el barrido del comercio. Uno que solo alcanza
        la rotación la detiene en esa página hasta que se corrija o se elimine: se avisa, el estado
        se agrega a `crowded` y se sigue con las cabezas y los demás estados.
        """
        window = max(limit, SCAN_WINDOW)
        # Solo las lecturas de la rotación toleran un registro ilegible, no las del cursor.
        sessions = cast("SessionRepository", _RotationSessions(self._c.sessions))
        scan = SessionScan(replace(self._c, sessions=sessions), tenant_id, "overdue")
        found: dict[str, OnboardingSession] = {}
        for state in sorted(EXPIRABLE_STATES):
            head = self._c.sessions.list_by_state(tenant_id, state, limit=window)
            found.update((s.session_id.value, s) for s in head if s.is_overdue(now=now))
            if len(head) < window:
                continue
            scan.reads_capped = False
            try:
                for session in scan.walk(
                    state, read_limit=window, keep=lambda s: s.is_overdue(now=now)
                ):
                    found[session.session_id.value] = session
            except _UnreadableRecordError as exc:
                # Sin identificador ni contenido: solo el comercio y el código.
                _logger.warning(
                    "registro ilegible en la rotación de altas por vencer",
                    tenant=tenant_id.value,
                    code=exc.code,
                )
                crowded.append(state)
            else:
                if scan.reads_capped:
                    crowded.append(state)
        return sorted(
            ((s.expires_at or now, s) for s in found.values()), key=lambda entry: entry[0]
        )

    def _candidates(
        self,
        tenant_id: TenantId,
        limit: int,
        now: datetime,
        full: list[SessionState],
        crowded: list[SessionState],
    ) -> Iterator[tuple[OnboardingSession, str]]:
        """Vencidas y trabadas con su motivo, hasta `limit` entre los dos grupos.

        Primero las vencidas por fecha (`_overdue`), de la que venció antes a la que venció
        después, sin usar el cupo reservado. Con el cupo restante, las trabadas, por estado y fecha
        de creación, desde donde quedó la corrida anterior (`SessionScan`); se entregan a medida
        que se encuentran, así un corte por tiempo conserva lo avanzado. Lo que las trabadas no
        usen vuelve a las vencidas.

        Las lecturas de trabadas no pasan de `STALLED_SCAN_LIMIT`: cada estado recibe una parte
        igual de lo que queda, y lo que no usa pasa a los siguientes. Los estados que llenan su
        parte se agregan a `full`.

        El cupo de trabadas también se reparte por partes iguales entre los estados; una segunda
        vuelta entrega lo sobrante a los que llenaron su parte.

        Límites conocidos:

        * Si en un estado entran en cada corrida tantas altas vigentes como la ventana de vencidas,
          su cursor puede no dar la vuelta.
        * Cuando las vencidas llenan su parte, con topes de 5 a 19 la reserva de trabadas es de 1 a
          3 y no alcanza a los cuatro estados. Con un tope menor que 4 no hay reparto. Los
          manejadores usan siempre el tope por omisión (500).
        * Al cortar por cupo, las lecturas de trabadas pueden exceder `STALLED_SCAN_LIMIT` en menos
          de una página por recorrido: la página se lee entera y solo se cuenta lo procesado. La
          segunda vuelta agrega recorridos.
        """
        due = self._overdue(tenant_id, limit, now, crowded)
        first = due[: limit - limit // STALLED_RESERVE_DIVISOR]
        for _, session in first:
            yield session, "ttl_expired"

        remaining = limit - len(first)
        budget = STALLED_SCAN_LIMIT
        scan = SessionScan(self._c, tenant_id, "stalled")
        seen: set[str] = set()

        def stalled(session: OnboardingSession) -> bool:
            return session.session_id.value not in seen and session.is_stalled(
                self._last_movement(tenant_id, session), now=now
            )

        pending = sorted(STALLED_STATES)
        # Primera vuelta: cupo por partes iguales. Segunda: lo sobrante, para quien llenó su parte.
        for fair in (True, False):
            capped: list[SessionState] = []
            for position, state in enumerate(pending):
                if remaining <= 0:
                    break
                left = len(pending) - position
                # Las marcas se acumulan: aquí interesan las de este recorrido.
                scan.reads_capped = scan.takes_capped = False
                for session in scan.walk(
                    state,
                    read_limit=budget // left,
                    take_limit=max(1, remaining // left) if fair else remaining,
                    # Quien se creó hace menos del plazo no puede llevar tanto sin movimiento.
                    older_than=now - STALLED_AFTER,
                    keep=stalled,
                ):
                    seen.add(session.session_id.value)
                    yield session, "stalled"
                    remaining -= 1
                budget -= scan.read
                if scan.reads_capped:
                    full.append(state)
                elif scan.takes_capped:
                    capped.append(state)
            pending = capped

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
