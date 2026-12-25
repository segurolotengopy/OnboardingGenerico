"""Caso de uso: vencer las altas abandonadas de un inquilino.

Una sesión que no llegó a decidirse antes de su fecha de vencimiento pasa a `EXPIRED`
(doc 03 §3); a partir de ahí la purga la trata como sesión incompleta. Sin este barrido,
un alta abandonada no se purgaría nunca. Está pensado para un disparador programado y se
puede repetir sin efecto: lo ya vencido deja de estar en los estados que se revisan.

Las vencidas se buscan por fecha de vencimiento (`list_overdue`, ADR-0025). Una con el registro
ilegible se salta y el trabajo termina en error después de barrer a todos los comercios.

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
    from ..ports.repository import ExpiryPosition

_logger = get_logger("application.expire_stale_sessions")

#: Tope de sesiones que una corrida intenta vencer.
DEFAULT_MAX_SESSIONS: Final[int] = 500

#: Una de cada `STALLED_RESERVE_DIVISOR` del tope queda reservada para las trabadas, para que las
#: vencidas no las dejen sin cupo. Lo que no usen vuelve a las vencidas.
STALLED_RESERVE_DIVISOR: Final[int] = 5

#: Altas vencidas que se piden al repositorio de una vez.
OVERDUE_PAGE: Final[int] = 200

#: Tope de altas vencidas que se releen por comercio y corrida. Solo se supera el cupo de
#: vencimientos cuando muchas posiciones no sirven: registros ilegibles o un listado atrasado.
OVERDUE_READ_LIMIT: Final[int] = 5000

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
    #: Se llegó al tope de lectura de altas vencidas o algún estado llenó el de trabadas. Puede
    #: salir verdadera sin que falte nada.
    scan_limit_reached: bool = False
    #: La corrida venció tantas como su tope (contando las cambiadas): pueden quedar más.
    max_sessions_reached: bool = False
    #: Altas vencidas cuyo registro no se pudo leer: se saltaron y siguen sin vencer.
    unreadable_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "sessions_expired": list(self.sessions_expired),
            "expired_count": len(self.sessions_expired),
            "skipped_changed": list(self.skipped_changed),
            "skipped_count": len(self.skipped_changed),
            "scan_limit_reached": self.scan_limit_reached,
            "max_sessions_reached": self.max_sessions_reached,
            "unreadable_count": self.unreadable_count,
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
    """Barre cada inquilino; un fallo o un registro ilegible no detienen a los demás.

    Al terminar todos, lanza `ExpiryIncompleteError` si alguno falló o tuvo registros ilegibles.
    """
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
            unreadable_count=outcome.unreadable_count,
        )
        if outcome.unreadable_count:
            failed += 1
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
            unreadable: list[str] = []
            truncated: list[int] = []
            candidates = self._candidates(
                tenant_id, command.max_sessions, now, full, unreadable, truncated
            )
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
            if truncated:
                _logger.warning(
                    "tope de lectura de altas por vencer alcanzado",
                    tenant=tenant_id.value,
                    scan_limit=OVERDUE_READ_LIMIT,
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
                scan_limit_reached=bool(full or truncated),
                max_sessions_reached=capped,
                unreadable_count=len(unreadable),
            )

    def _overdue(
        self,
        tenant_id: TenantId,
        limit: int,
        now: datetime,
        unreadable: list[str],
        truncated: list[int],
    ) -> list[OnboardingSession]:
        """Hasta `limit` altas vencidas, de la que venció antes a la que venció después.

        Recorre las posiciones de `list_overdue` y relee cada una; descarta la que ya no existe o
        ya no está vencida. Un registro ilegible se salta: su código se agrega a `unreadable`.
        Los errores de aislamiento y del almacén se propagan. Si llega a `OVERDUE_READ_LIMIT`
        posiciones sin reunir `limit` ni agotar el listado, lo anota en `truncated`.
        """
        found: list[OnboardingSession] = []
        read = 0
        after: ExpiryPosition | None = None
        while len(found) < limit:
            size = min(OVERDUE_PAGE, OVERDUE_READ_LIMIT - read)
            if size <= 0:
                truncated.append(read)
                break
            page = self._c.sessions.list_overdue(tenant_id, now=now, limit=size, after=after)
            for position in page:
                read += 1
                try:
                    session = self._c.sessions.find(tenant_id, position.session_id)
                except _UNREADABLE_RECORD_ERRORS as exc:
                    # Sin identificador ni contenido: el texto del error puede citar el valor.
                    code = exc.code if isinstance(exc, OnboardingError) else type(exc).__name__
                    _logger.warning(
                        "registro ilegible entre las altas vencidas",
                        tenant=tenant_id.value,
                        code=code,
                    )
                    unreadable.append(code)
                    continue
                if session is not None and session.is_overdue(now=now):
                    found.append(session)
                    if len(found) >= limit:
                        break
            if len(page) < size:
                break
            after = page[-1]
        return found

    def _candidates(
        self,
        tenant_id: TenantId,
        limit: int,
        now: datetime,
        full: list[SessionState],
        unreadable: list[str],
        truncated: list[int],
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

        * Un registro ilegible de un estado trabado hace fallar el barrido del comercio, después
          de vencidas las altas por fecha que entran en la primera parte del cupo.
        * Cuando las vencidas llenan su parte, con topes de 5 a 19 la reserva de trabadas es de 1 a
          3 y no alcanza a los cuatro estados. Con un tope menor que 4 no hay reparto. Los
          manejadores usan siempre el tope por omisión (500).
        * Al cortar por cupo, las lecturas de trabadas pueden exceder `STALLED_SCAN_LIMIT` en menos
          de una página por recorrido: la página se lee entera y solo se cuenta lo procesado. La
          segunda vuelta agrega recorridos.
        """
        due = self._overdue(tenant_id, limit, now, unreadable, truncated)
        first = due[: limit - limit // STALLED_RESERVE_DIVISOR]
        for session in first:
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

        for session in due[len(first) : len(first) + remaining]:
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
