"""Caso de uso: purga de datos por retención y crypto-shredding de tenant.

Tres realidades legales que este caso de uso codifica:

1. **El reloj de retención no arranca en `DECIDED`.** Los plazos AML se
   computan desde la finalización de la relación comercial, y solo el
   requirente sabe cuándo ocurre. Por eso `RETAINED → PURGED` depende de un
   evento externo más el plazo de la jurisdicción, nunca de la fecha de la
   sesión.
2. **Bloqueo no es borrado.** `BLOCKED` corresponde a la limitación del
   tratamiento del art. 18 del GDPR: los datos se conservan pero su
   tratamiento queda restringido a cumplir la obligación legal.
3. **Una sesión sin decisión se cancela y se purga en el mismo acto** cuando se pide su
   supresión, por identificador o en la baja del inquilino (`shred_tenant_key`). El barrido
   programado de retención no toca las sesiones en curso. Un expediente decidido solo se purga
   entero cuando venció su plazo de retención (`domain.retention`) o el comercio no está obligado
   ni declaró un plazo propio;
   antes, un pedido de borrado solo elimina la biometría y lo deja `BLOCKED`. Los plazos no están
   verificados con asesoría legal.
   La baja exige un comercio suspendido y la clave se destruye con el protocolo `closing`
   (ADR-0024): el pedido nunca la destruye en el acto; la completa el barrido, o el pedido
   repetido, pasadas 2 horas y solo sin expedientes decididos.
4. **La constancia de que la sesión existió sobrevive.** El log de auditoría
   no se borra: se conserva sin PII. Borrarlo destruiría la prueba de que la
   supresión se ejecutó. La sesión misma queda como una marca mínima (`PURGED`,
   sin sujeto ni referencia externa); purgar de nuevo una marca no tiene efecto.

El crypto-shredding es el mecanismo que hace efectivo el borrado cuando el
borrado físico no lo es (copias de seguridad, réplicas, almacenamiento
inmutable). Advertencia operativa: **Cloud KMS no permite destrucción
inmediata** —por defecto 30 días, configurable—, y el mínimo configurable no
está documentado; verificarlo antes de comprometer un SLA de borrado.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..crypto.material_cache import tenant_cache_prefix
from ..domain.enums import ArtifactSlot, EventType, SessionState
from ..domain.retention import UNNOTIFIED_ALERT_DAYS, RetentionPolicy
from ..domain.session import UNDECIDED_STATES, OnboardingSession
from ..domain.value_objects import SessionId, TenantId, utc_now
from ..errors import (
    ConcurrencyError,
    ConfigurationError,
    DomainError,
    LockAcquisitionError,
    OnboardingError,
    ValidationError,
)
from ..observability import correlation_scope, get_logger
from ..ports.repository import CLAIMS_SCOPE
from .pending_audit import PendingAudit
from .session_scan import SessionScan
from .tenant_state import OFFBOARDING_SCOPE

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.purge_tenant_data")

#: Estados de sesión incompleta que se purgan sin esperar plazo AML.
INCOMPLETE_STATES: tuple[SessionState, ...] = (
    SessionState.EXPIRED,
    SessionState.ABANDONED,
    SessionState.CANCELLED,
)

#: Código con que se informa un expediente que la retención legal no deja purgar entero.
RETENTION_ACTIVE_CODE: str = "OG_RETENTION_ACTIVE"

#: Ranuras cuyo contenido es biométrico y se borra aunque el expediente esté bajo retención.
BIOMETRIC_SLOTS: tuple[ArtifactSlot, ...] = (
    ArtifactSlot.SELFIE,
    ArtifactSlot.LIVENESS_VIDEO,
    ArtifactSlot.LIVENESS_REFERENCE,
)

#: Ranuras biométricas que el cliente sube y cuyas claves se sellan. Las del documento no se
#: sellan nunca: sellar borra su contenido.
_SEALED_BIOMETRIC_SLOTS: tuple[ArtifactSlot, ...] = (
    ArtifactSlot.SELFIE,
    ArtifactSlot.LIVENESS_VIDEO,
)

#: Lecturas por estado y comercio en una pasada del barrido; la siguiente continúa donde quedó.
SWEEP_READ_LIMIT: int = 2500

#: Lecturas por estado en una baja pedida: es un acto expreso y el avance se guarda por página.
OFFBOARDING_READ_LIMIT: int = 10_000

#: Sesiones incompletas que el barrido purga por estado en una pasada.
INCOMPLETE_TAKE_LIMIT: int = 500

#: Estados con decisión: mientras quede un expediente en ellos, la clave no se destruye.
_DECIDED_STATES: tuple[SessionState, ...] = (
    SessionState.DECIDED,
    SessionState.RETAINED,
    SessionState.BLOCKED,
)

#: Motivo, sin datos personales, de un expediente cuyo plazo no se pudo evaluar.
RETENTION_UNEVALUATED_CODE: str = "OG_RETENTION_UNEVALUATED"

#: Motivo, sin datos personales, de un vencido por trabado cuya fecha de vencimiento no se entiende.
STALLED_AT_INVALID_CODE: str = "OG_STALLED_AT_INVALID"

#: Motivo, sin datos personales, de un pedido omitido por la limitación del tratamiento.
RESTRICTED_CODE: str = "OG_PROCESSING_RESTRICTED"

#: Antigüedad mínima del pedido de baja para destruir la clave: agota las peticiones en vuelo.
OFFBOARDING_MIN_AGE: timedelta = timedelta(hours=2)

#: A partir de esta antigüedad un `closing` se considera abandonado: supera las 6 horas que
#: puede durar el trabajo de purga.
CLOSING_ORPHAN_AFTER: timedelta = timedelta(hours=7)

#: Recurso del mutex distribuido de la purga.
PURGE_LOCK_RESOURCE: str = "gdpr-purge"

#: Identificadores por aviso: el registro recorta las listas más largas.
_IDS_PER_WARNING: int = 20


@dataclass(frozen=True, slots=True)
class PurgeCommand:
    """Petición de purga."""

    tenant_id: str
    principal: str = "svc-gdpr"
    correlation_id: str | None = None
    #: Purga las sesiones incompletas más antiguas que este umbral.
    incomplete_older_than_seconds: int = 604_800
    #: Sesión concreta a purgar, o `None` para el barrido completo.
    session_id: str | None = None
    #: Destruye el material de clave del tenant. **Irreversible.**
    shred_tenant_key: bool = False
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """Resultado del barrido de purga."""

    tenant_id: str
    sessions_purged: tuple[str, ...]
    objects_deleted: int
    records_deleted: int
    key_shredded: bool
    skipped_blocked: tuple[str, ...]
    dry_run: bool
    #: Sesiones que ya eran una marca de purga (o que otra purga cerró a la vez).
    skipped_purged: tuple[str, ...] = ()
    #: Sesiones con un conflicto de escritura que quedaron sin purgar; hay que repetir la purga.
    failed: tuple[str, ...] = ()
    #: Expedientes bajo retención legal (`session_id`, `code`, `purgeable_from`). No son fallos.
    retained: tuple[Mapping[str, str | None], ...] = ()
    #: `True` si la baja no destruye la clave porque quedan expedientes decididos.
    key_withheld: bool = False
    #: Motivo (`session_id`, `code`) de las sesiones de `failed` cuyo plazo no se entendió.
    failure_reasons: tuple[Mapping[str, str], ...] = ()
    #: Expedientes retenidos o bloqueados, sin fecha de fin de relación y con más de
    #: `UNNOTIFIED_ALERT_DAYS` días. Es un informe: no son fallos ni se borran por esto.
    unnotified: tuple[str, ...] = ()
    #: Código del error que dejó sin completar la baja del comercio; el resto del resultado vale.
    offboarding_error: str | None = None
    #: Se llegó a un tope de lectura: `retained` y `unnotified` son parciales y la próxima
    #: pasada continúa. No es un fallo.
    scan_limit_reached: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "sessions_purged": list(self.sessions_purged),
            "objects_deleted": self.objects_deleted,
            "records_deleted": self.records_deleted,
            "key_shredded": self.key_shredded,
            "skipped_blocked": list(self.skipped_blocked),
            "dry_run": self.dry_run,
            "skipped_purged": list(self.skipped_purged),
            "failed": list(self.failed),
            "retained": [dict(entry) for entry in self.retained],
            "key_withheld": self.key_withheld,
            "failure_reasons": [dict(entry) for entry in self.failure_reasons],
            "unnotified": list(self.unnotified),
            "offboarding_error": self.offboarding_error,
            "scan_limit_reached": self.scan_limit_reached,
        }


class PurgeTenantData:
    """Ejecuta la purga bajo mutex distribuido con token de vallado."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: PurgeCommand) -> PurgeResult:
        tenant_id = TenantId(command.tenant_id)
        with correlation_scope(correlation_id=command.correlation_id, tenant_id=tenant_id.value):
            self._c.authorization.assert_authorized(command.principal, tenant_id, "tenant:purge")
            # Un identificador vacío contaría como pedido de borrado y recorrería todo el comercio.
            if command.session_id is not None and not command.session_id.strip():
                raise ValidationError("identificador de sesión vacío", field="session_id")
            # La baja es del comercio entero: se rechaza antes de escribir su constancia.
            if command.session_id is not None and command.shred_tenant_key:
                raise ValidationError(
                    "la baja del comercio no admite una sesión", field="session_id"
                )

            # Antes de todo: la baja de un comercio activo se rechaza sin escribir nada.
            suspension_id = self._require_suspended(tenant_id) if command.shred_tenant_key else None
            token = self._acquire(tenant_id)
            closing = None
            released = True
            try:
                if suspension_id is not None and not command.dry_run:
                    self._request_offboarding(tenant_id, suspension_id)
                result = self._run(tenant_id, command)
                # La baja se completa al terminar un barrido sin sesión ni simulacro.
                if command.session_id is None and not command.dry_run:
                    result, closing = self._prepare_closing(tenant_id, command, result)
            finally:
                released = self._release(tenant_id, token)

            if closing is not None:
                result = self._finish_closing(tenant_id, closing, result, released=released)
            return result

    # -- Interno -----------------------------------------------------------

    def _acquire(self, tenant_id: TenantId) -> str:
        try:
            return self._c.locks.acquire(tenant_id, PURGE_LOCK_RESOURCE, ttl_seconds=300)
        except LockAcquisitionError:
            _logger.warning("ya hay una purga en curso para el tenant")
            raise

    def _release(self, tenant_id: TenantId, token: str) -> bool:
        """Suelta el cerrojo. Un fallo aquí no cambia el resultado: el cerrojo vence solo.

        Devuelve `False` solo si el almacén falló y el cerrojo pudo quedar tomado.
        """
        try:
            released = self._c.locks.release(tenant_id, PURGE_LOCK_RESOURCE, token)
        except Exception as exc:
            # Un `code` que no es texto podría traer datos del SDK.
            code = getattr(exc, "code", None)
            _logger.warning(
                "no se pudo soltar el cerrojo de la purga: vence solo",
                code=code if isinstance(code, str) else type(exc).__name__,
            )
            return False
        if not released:
            _logger.warning("el cerrojo de la purga ya no era propio al soltarlo")
        return True

    def _run(self, tenant_id: TenantId, command: PurgeCommand) -> PurgeResult:
        now = utc_now()
        offboarding = command.shred_tenant_key
        # Hay pedido de borrado sobre los expedientes: por sesión o por baja del inquilino.
        requested = command.session_id is not None or offboarding
        purged: list[str] = []
        blocked: list[str] = []
        already_purged: list[str] = []
        failed: list[str] = []
        retained: list[Mapping[str, str | None]] = []
        failure_reasons: list[Mapping[str, str]] = []
        unnotified: list[str] = []
        objects_deleted = 0
        records_deleted = 0

        # Cada clase de pasada lleva su cursor; el simulacro no lo mueve.
        scan = SessionScan(
            self._c,
            tenant_id,
            "offboarding" if offboarding else "retention",
            save=not command.dry_run,
        )
        for session in self._sessions_to_purge(tenant_id, command, now, scan):
            # El pedido sobre una sola sesión no es un informe del comercio.
            if command.session_id is None and _is_unnotified(session, now):
                unnotified.append(session.session_id.value)
            if not requested:
                try:
                    # Sin esta fecha no se sabe si ya esperó: queda sin purgar y se informa.
                    _ = session.stalled_at
                except ValidationError:
                    _logger.warning("fecha de vencimiento por trabado inválida")
                    failed.append(session.session_id.value)
                    failure_reasons.append(
                        {
                            "session_id": session.session_id.value,
                            "code": STALLED_AT_INVALID_CODE,
                        }
                    )
                    continue
            if (
                session.state is SessionState.BLOCKED
                and "erasure_requested_at" not in session.attributes
            ):
                # Limitación del tratamiento (art. 18 GDPR): no se borra.
                if requested and not command.dry_run:
                    try:
                        self._record_skipped_request(
                            tenant_id, session.session_id, command.principal
                        )
                    except ConcurrencyError:
                        # Sin constancia va a `failed`; los demás expedientes siguen.
                        _logger.warning("conflicto de auditoría al registrar el pedido omitido")
                        failed.append(session.session_id.value)
                        continue
                blocked.append(session.session_id.value)
                continue
            if session.state is SessionState.PURGED:
                # Ya es la marca de purga: no hay nada que auditar. Se vuelven a borrar los
                # datos derivados, porque un documento en vuelo pudo escribirlos después.
                already_purged.append(session.session_id.value)
                if not command.dry_run:
                    self._erase_derived_data(tenant_id, session.session_id)
                continue
            if session.state is SessionState.DECIDED and requested:
                # Sin sellar no conserva biometría: se sella y sigue como los demás.
                try:
                    session = self._seal(tenant_id, session, command)
                except ConcurrencyError:
                    _logger.warning("conflicto de escritura al sellar el expediente")
                    failed.append(session.session_id.value)
                    continue
            # Un expediente ya reservado no se vuelve a evaluar: la reserva solo se gana cuando
            # la purga estaba permitida y sus objetos pueden estar borrados en parte.
            if (
                session.state in {SessionState.RETAINED, SessionState.BLOCKED}
                and not session.is_claimed_for_purge
            ):
                # Se evalúa antes de reservar la purga. Ante cualquier duda sobre el plazo se
                # conserva el expediente, pero la biometría se borra igual.
                policy, deadline, unevaluated = None, None, False
                try:
                    policy = RetentionPolicy.from_config(
                        self._c.config.get_tenant_config(tenant_id)
                    )
                    deadline = policy.purgeable_from(
                        session.created_at, session.relationship_ended_at
                    )
                except (ConfigurationError, ValidationError) as exc:
                    _logger.warning(
                        "retención sin evaluar: el expediente no se borra", code=exc.code
                    )
                    policy, unevaluated = None, True
                expired = deadline is not None and deadline <= now
                # Un comercio no obligado y sin plazo propio borra todo ante un pedido; el
                # barrido no basta. Con plazo propio, conserva como los demás.
                exempt = (
                    policy is not None and not policy.regulated and not policy.days and requested
                )
                if not (expired or exempt):
                    # Un pedido (también la baja) borra la biometría; el barrido solo retoma un
                    # borrado ya pedido que quedó a medias.
                    interrupted = (
                        session.state is SessionState.BLOCKED
                        and "biometrics_erased_at" not in session.attributes
                    )
                    if not command.dry_run and (requested or interrupted):
                        try:
                            deleted, complete = self._minimize(
                                tenant_id,
                                session,
                                command.principal,
                                now,
                                deadline,
                                RETENTION_UNEVALUATED_CODE
                                if unevaluated
                                else RETENTION_ACTIVE_CODE,
                            )
                        except OnboardingError as exc:
                            # Conflicto de versión o almacén: sin constancia de borrado.
                            _logger.warning("la biometría quedó sin borrar", code=exc.code)
                            failed.append(session.session_id.value)
                            continue
                        objects_deleted += deleted
                        if not complete:
                            failed.append(session.session_id.value)
                            continue
                    if unevaluated:
                        failed.append(session.session_id.value)
                        failure_reasons.append(
                            {
                                "session_id": session.session_id.value,
                                "code": RETENTION_UNEVALUATED_CODE,
                            }
                        )
                        continue
                    retained.append(
                        {
                            "session_id": session.session_id.value,
                            "code": RETENTION_ACTIVE_CODE,
                            "purgeable_from": deadline.isoformat() if deadline else None,
                        }
                    )
                    continue
            # Las transiciones se validan antes de borrar nada: un expediente decidido y sin
            # sellar no se purga. Sin decisión, primero se cancela.
            cancelled = session.state in UNDECIDED_STATES
            claimed = session.claim_for_purge()
            marker = claimed.purge()
            if command.dry_run:
                purged.append(session.session_id.value)
                continue

            audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
            audit.append(
                EventType.PURGE_REQUESTED,
                actor=command.principal,
                attributes={"previous_state": str(session.state)},
            )
            if cancelled:
                audit.append(
                    EventType.SESSION_STATE_CHANGED,
                    actor=command.principal,
                    attributes={
                        "previous_state": str(session.state),
                        "state": str(SessionState.CANCELLED),
                        "reason": "erasure_requested",
                    },
                )
            try:
                # Nada se borra sin haber ganado antes un guardado con versión: desde aquí
                # ninguna decisión ni envío con una copia anterior puede guardar.
                audit.commit(claimed, expected_version=session.version)
                deleted = self._c.storage.delete_prefix(
                    tenant_id, f"sessions/{session.session_id.value}/"
                )
                objects_deleted += deleted
                # Después del borrado: una dirección de subida aún vigente no debe poder dejar
                # contenido. La marca de purga ya no tiene las claves, así que se sellan antes.
                sealed = self._seal_uploads(tenant_id, claimed)
                # Va antes de la marca: un fallo deja la sesión sin marcar y se repite.
                self._erase_derived_data(tenant_id, session.session_id)
                if not sealed:
                    # La sesión queda sin marcar, con su registro de claves: se repite.
                    failed.append(session.session_id.value)
                    continue
                # La marca reemplaza al expediente con el guardado normal, junto con el último
                # evento: sin la constancia la marca no se guarda y la purga se puede repetir.
                audit.append(
                    EventType.PURGE_COMPLETED,
                    actor=command.principal,
                    attributes={"objects_deleted": deleted},
                )
                audit.commit(marker, expected_version=claimed.version)
            except ConcurrencyError:
                current = self._c.sessions.find(tenant_id, session.session_id)
                if current is not None and current.state is SessionState.PURGED:
                    # Otra purga cerró la misma sesión mientras esta borraba los objetos.
                    already_purged.append(session.session_id.value)
                elif (
                    current is not None
                    and current.state is SessionState.BLOCKED
                    and session.state is not SessionState.BLOCKED
                ):
                    blocked.append(session.session_id.value)
                else:
                    # Se sigue con las demás y se informa: no se pierde el resultado parcial.
                    _logger.warning("conflicto de escritura durante la purga: queda sin purgar")
                    failed.append(session.session_id.value)
                continue
            except Exception as exc:
                # El primer fallo se propaga. Un expediente que ya estaba reservado y vuelve a
                # fallar se informa, para que no detenga el barrido de los demás en cada pasada.
                if not session.is_claimed_for_purge:
                    raise
                _logger.warning(
                    "no se pudo completar la purga de un expediente reservado",
                    code=str(getattr(exc, "code", type(exc).__name__)),
                )
                failed.append(session.session_id.value)
                continue
            records_deleted += 1
            purged.append(session.session_id.value)

        limit_reached = scan.reads_capped or scan.takes_capped
        # Una sesión creada o movida durante la baja puede quedar en un estado ya recorrido. La
        # baja purga sin condición las incompletas y sin decidir: ningún resto queda sin aviso.
        if not limit_reached and offboarding and not command.dry_run:
            limit_reached = self._has_unpurged(tenant_id, (*INCOMPLETE_STATES, *UNDECIDED_STATES))
        if limit_reached:
            _logger.warning(
                "tope de lectura de la purga alcanzado: la próxima corrida continúa",
                tenant=tenant_id.value,
            )

        # Sin la clave, un expediente que se debe conservar quedaría ilegible.
        key_withheld = command.shred_tenant_key and (
            bool(retained) or self._has_decided_files(tenant_id, purged, command.dry_run)
        )
        if key_withheld:
            _logger.warning(
                "la clave del tenant no se destruye: quedan expedientes decididos",
                retained_sessions=len(retained),
            )
        if key_withheld and not command.dry_run:
            self._record_withheld_key(tenant_id, retained, complete=not limit_reached)

        # Lo que esta misma pasada purgó (o habría purgado) ya no espera ningún aviso.
        gone = {*purged, *already_purged}
        unnotified = [session_id for session_id in unnotified if session_id not in gone]
        _warn_unnotified(unnotified)

        self._c.telemetry.increment("sessions_purged", value=len(purged))
        return PurgeResult(
            tenant_id=tenant_id.value,
            sessions_purged=tuple(purged),
            objects_deleted=objects_deleted,
            records_deleted=records_deleted,
            key_shredded=False,
            skipped_blocked=tuple(blocked),
            dry_run=command.dry_run,
            skipped_purged=tuple(already_purged),
            failed=tuple(failed),
            retained=tuple(retained),
            key_withheld=key_withheld,
            failure_reasons=tuple(failure_reasons),
            unnotified=tuple(unnotified),
            scan_limit_reached=limit_reached,
        )

    def _has_decided_files(self, tenant_id: TenantId, purged: list[str], dry_run: bool) -> bool:
        """`True` si queda algún expediente decidido (en un simulacro, sin contar los purgables)."""
        # El simulacro no borra nada: hay que descartar los que la purga habría eliminado. A lo
        # sumo `len(purged)` de las leídas son purgables: con una más, el resultado es exacto.
        gone = set(purged)
        limit = len(purged) + 1 if dry_run else 1
        return any(
            session.session_id.value not in gone
            for state in _DECIDED_STATES
            for session in self._c.sessions.list_by_state(tenant_id, state, limit=limit)
        )

    def _sessions_to_purge(
        self, tenant_id: TenantId, command: PurgeCommand, now: datetime, scan: SessionScan
    ) -> Iterator[OnboardingSession]:
        """Candidatas de la purga, a medida que se recorren; ningún listado es ilimitado.

        Lo que supera los topes queda para las pasadas siguientes, desde donde quedó `scan`.
        `BLOCKED` va antes que `RETAINED` porque la purga pasa expedientes de uno al otro.
        La baja repite la vuelta mientras encuentre sesiones nuevas.
        """
        if command.session_id:
            session = self._c.sessions.find(tenant_id, SessionId(command.session_id))
            if session is None:
                raise ValidationError("la sesión indicada no existe", field="session_id")
            yield session
            return

        offboarding = command.shred_tenant_key
        read_limit = OFFBOARDING_READ_LIMIT if offboarding else SWEEP_READ_LIMIT
        # En la baja no se espera antigüedad: no debe quedar ninguna sesión sin decidir.
        cutoff = (
            None if offboarding else now - timedelta(seconds=command.incomplete_older_than_seconds)
        )

        def due(session: OnboardingSession) -> bool:
            # Un vencido por trabado espera desde que venció, no desde que se creó.
            return cutoff is None or not _still_waiting(session, cutoff)

        # En la baja también las sin decidir, y los decididos sin sellar pierden la biometría.
        states = (
            (*UNDECIDED_STATES, SessionState.BLOCKED, SessionState.RETAINED, SessionState.DECIDED)
            if offboarding
            else (SessionState.BLOCKED, SessionState.RETAINED)
        )
        # Lecturas que le quedan a cada estado: las vueltas de repaso gastan el mismo presupuesto.
        budget = dict.fromkeys((*INCOMPLETE_STATES, *states), read_limit)
        seen: set[str] = set()
        while True:
            found = False
            for state in budget:
                incomplete = state in INCOMPLETE_STATES
                for session in scan.walk(
                    state,
                    read_limit=budget[state],
                    take_limit=INCOMPLETE_TAKE_LIMIT if incomplete and not offboarding else None,
                    older_than=cutoff if incomplete else None,
                    keep=due if incomplete else None,
                ):
                    if session.session_id.value not in seen:
                        seen.add(session.session_id.value)
                        found = True
                        yield session
                budget[state] -= scan.read
            # La baja repite la vuelta mientras la anterior haya entregado alguna sesión nueva:
            # pudo crearse o moverse otra a un estado ya recorrido. El presupuesto la acota.
            if not found or not offboarding or command.dry_run:
                return

    def _shred_key(self, tenant_id: TenantId) -> bool:
        shredded = self._c.keys.shred_tenant_key(tenant_id)
        self._c.key_cache.invalidate_prefix(tenant_cache_prefix(tenant_id.value))
        _logger.warning(
            "material de clave del tenant destruido: los datos cifrados son irrecuperables",
            key_shredded=shredded,
        )
        return shredded

    # -- Baja del comercio (ADR-0024) ---------------------------------------

    def _require_suspended(self, tenant_id: TenantId) -> str:
        """Identificador de la suspensión vigente; rechaza un comercio que no está suspendido."""
        suspension_id = self._suspension_of(tenant_id)
        if suspension_id is None:
            raise DomainError(
                "la baja exige un comercio suspendido: suspéndalo antes",
                tenant_id=tenant_id.value,
            )
        return suspension_id

    def _suspension_of(self, tenant_id: TenantId) -> str | None:
        config = self._c.config.get_tenant_config(tenant_id)
        suspension_id = config.get("suspension_id")
        if config.get("active") is not False or not isinstance(suspension_id, str):
            return None
        return suspension_id or None

    def _offboarding(self, tenant_id: TenantId) -> Mapping[str, Any] | None:
        return self._c.idempotency.result_for(tenant_id, OFFBOARDING_SCOPE, tenant_id.value)

    def _complete_offboarding(self, tenant_id: TenantId, suspension_id: str) -> None:
        """`completed` es incondicional: con la clave destruida debe ganar siempre."""
        self._c.idempotency.record_result(
            tenant_id,
            OFFBOARDING_SCOPE,
            tenant_id.value,
            {"status": "completed", "suspension_id": suspension_id},
        )

    def _replace_offboarding(
        self,
        tenant_id: TenantId,
        record: Mapping[str, Any] | None,
        status: str,
        suspension_id: str,
        **details: str | None,
    ) -> Mapping[str, Any] | None:
        """Guarda la constancia solo si sigue siendo `record`; `None` si otro la cambió."""
        replacement = {"status": status, "suspension_id": suspension_id, **details}
        replaced = self._c.idempotency.replace_result(
            tenant_id,
            OFFBOARDING_SCOPE,
            tenant_id.value,
            replacement,
            expected=record,
        )
        return replacement if replaced else None

    def _request_offboarding(self, tenant_id: TenantId, suspension_id: str) -> None:
        """Constancia `pending` del pedido. Repetirlo conserva la fecha del primero."""
        now = utc_now()
        current = self._offboarding(tenant_id)
        record = current or {}
        if self._complete_if_destroyed(tenant_id, record):
            return
        status = record.get("status")
        same = record.get("suspension_id") == suspension_id
        # `completed` es definitivo y un `closing` en curso no se pisa.
        if status == "completed" or (status == "closing" and (same or not _orphaned(record, now))):
            return
        if status == "pending" and same:
            return
        replaced = self._replace_offboarding(
            tenant_id,
            current,
            "pending",
            suspension_id,
            requested_at=now.isoformat(),
            reason=None,
            purgeable_from=None,
        )
        if replaced is None:
            raise ConcurrencyError("la baja cambió entretanto: repita el pedido")

    def _record_withheld_key(
        self, tenant_id: TenantId, retained: list[Mapping[str, str | None]], *, complete: bool
    ) -> None:
        """Agrega al pedido pendiente, sin datos personales, por qué la clave se conserva."""
        record = self._offboarding(tenant_id)
        if record is None or record.get("status") != "pending":
            return
        deadlines = [entry["purgeable_from"] for entry in retained]
        known = [datetime.fromisoformat(d) for d in deadlines if d is not None]
        replaced = self._replace_offboarding(
            tenant_id,
            record,
            "pending",
            str(record["suspension_id"]),
            requested_at=str(record["requested_at"]),
            reason=RETENTION_ACTIVE_CODE,
            # Sin fecha si algún expediente no la tiene, o si no se vieron todos: no hay
            # estimación que dar.
            purgeable_from=max(known).isoformat()
            if complete and known and len(known) == len(deadlines)
            else None,
        )
        if replaced is None:
            _logger.warning("la baja cambió entretanto: no se anota por qué se conserva la clave")

    def _complete_if_destroyed(self, tenant_id: TenantId, record: Mapping[str, Any]) -> bool:
        """Con la clave ya destruida, termina el paso 5: la constancia pasa a `completed`.

        Nunca se reemplaza ni vuelve a `pending`, sea cual sea la suspensión: la API debe
        seguir cerrada. Repetir la destrucción completa la que haya quedado a medias.
        """
        if record.get("status") not in {"pending", "closing"}:
            return False
        if not self._c.keys.is_shredded(tenant_id):
            return False
        self._shred_key(tenant_id)
        self._complete_offboarding(tenant_id, str(record["suspension_id"]))
        return True

    def _prepare_closing(
        self, tenant_id: TenantId, command: PurgeCommand, result: PurgeResult
    ) -> tuple[PurgeResult, str | None]:
        """Condiciones y paso 1. Devuelve la suspensión cuya baja puede cerrarse, si la hay."""
        try:
            suspension_id = self._due_offboarding(tenant_id)
            if suspension_id is None or not self._may_shred(tenant_id, result):
                return result, None
            if not command.shred_tenant_key:
                # Paso 1: lo no decidido se purga con la lógica de la baja.
                rest = self._run(tenant_id, replace(command, shred_tenant_key=True))
                result = _merge_results(result, rest)
        except (OnboardingError, ValueError, KeyError) as exc:
            return _offboarding_failed(result, exc), None
        return result, suspension_id

    def _finish_closing(
        self, tenant_id: TenantId, suspension_id: str, result: PurgeResult, *, released: bool
    ) -> PurgeResult:
        try:
            # Un recorrido parcial pudo dejar sesiones: sin comprobarlo no se escribe `closing`.
            # No va en `_may_shred`, que también se evalúa antes de purgar lo no decidido.
            if not self._may_shred(tenant_id, result) or self._has_unpurged(tenant_id):
                return result
            shredded = self._close_offboarding(tenant_id, suspension_id, released=released)
            return replace(result, key_shredded=shredded)
        except (OnboardingError, ValueError, KeyError) as exc:
            return _offboarding_failed(result, exc)

    def _due_offboarding(self, tenant_id: TenantId) -> str | None:
        """Suspensión cuya baja ya puede completarse; limpia de paso un `closing` abandonado."""
        record = self._offboarding(tenant_id)
        if record is None or record.get("status") not in {"pending", "closing"}:
            return None
        if self._complete_if_destroyed(tenant_id, record):
            return None
        now = utc_now()
        config = self._c.config.get_tenant_config(tenant_id)
        if config.get("active") is not False:
            # Reactivado con la clave intacta: vuelve a `pending`, que ya queda anulada.
            if record["status"] == "closing" and _orphaned(record, now):
                _logger.warning("se limpia un cierre de baja abandonado de un comercio activo")
                replaced = self._replace_offboarding(
                    tenant_id,
                    record,
                    "pending",
                    str(record["suspension_id"]),
                    requested_at=str(record["requested_at"]),
                )
                if replaced is None:
                    _logger.warning("la baja cambió entretanto: el cierre no se limpia")
            return None
        suspension_id = self._suspension_of(tenant_id)
        if suspension_id is None or record.get("suspension_id") != suspension_id:
            return None
        if now - datetime.fromisoformat(str(record["requested_at"])) < OFFBOARDING_MIN_AGE:
            _logger.info("baja registrada: la clave se destruye pasadas 2 horas del pedido")
            return None
        return suspension_id

    def _may_shred(self, tenant_id: TenantId, result: PurgeResult) -> bool:
        """Nada quedó sin purgar y no hay expedientes decididos, retenidos ni bloqueados."""
        # Destruir la clave con sesiones sin purgar dejaría datos cifrados a medio borrar.
        return not (
            result.failed or result.key_withheld or self._has_decided_files(tenant_id, [], False)
        )

    def _close_offboarding(
        self, tenant_id: TenantId, suspension_id: str, *, released: bool
    ) -> bool:
        """Pasos 2 a 5: cerrojo nuevo, `closing`, relectura, destrucción y `completed`."""
        try:
            token = self._acquire(tenant_id)
        except LockAcquisitionError:
            # Ocupado por el cerrojo que esta pasada no pudo soltar: se informa, porque si el
            # fallo persiste la baja nunca se completa.
            if not released:
                raise
            return False  # el pedido sigue pendiente: lo completa otra pasada.
        try:
            record = self._offboarding(tenant_id) or {}
            if self._complete_if_destroyed(tenant_id, record):
                return False
            if (
                record.get("status") not in {"pending", "closing"}
                or record.get("suspension_id") != suspension_id
                or self._suspension_of(tenant_id) != suspension_id
            ):
                return False
            now = utc_now()
            # Un `closing` reciente de otra pasada no se deshace aquí.
            owns = record["status"] == "pending" or _orphaned(record, now)
            requested_at = str(record["requested_at"])
            # `closing_id` distingue dos pasadas del mismo instante.
            closing = self._replace_offboarding(
                tenant_id,
                record,
                "closing",
                suspension_id,
                requested_at=requested_at,
                closing_at=now.isoformat(),
                closing_id=uuid4().hex,
            )
            if closing is None:
                _logger.warning("la baja no se completa: la constancia cambió entretanto")
                return False
            if not self._still_closable(tenant_id, suspension_id):
                _logger.warning("la baja no se completa: el comercio o sus sesiones cambiaron")
                # Si entretanto otra pasada destruyó la clave, `closing` se conserva.
                if owns and not self._c.keys.is_shredded(tenant_id):
                    # Solo si el `closing` sigue siendo el propio: si no, se conserva.
                    self._replace_offboarding(
                        tenant_id,
                        closing,
                        "pending",
                        suspension_id,
                        requested_at=requested_at,
                    )
                return False
            # Una pasada detenida mucho tiempo puede haber perdido su `closing`: otra pudo
            # limpiarlo tras una reactivación, o escribir el suyo. Sin el propio no se destruye.
            if self._offboarding(tenant_id) != closing:
                _logger.warning("la baja no se completa: la constancia cambió antes de destruir")
                return False
            shredded = self._shred_key(tenant_id)
            self._complete_offboarding(tenant_id, suspension_id)
            return shredded
        finally:
            self._release(tenant_id, token)

    def _still_closable(self, tenant_id: TenantId, suspension_id: str) -> bool:
        """Relectura tras guardar `closing`: misma suspensión y ninguna sesión sin purgar."""
        return self._suspension_of(tenant_id) == suspension_id and not self._has_unpurged(tenant_id)

    def _has_unpurged(
        self, tenant_id: TenantId, states: tuple[SessionState, ...] | None = None
    ) -> bool:
        """`True` si queda alguna sesión sin purgar en `states` (por omisión, en cualquiera).

        Basta una lectura de una sesión por estado.
        """
        return any(
            self._c.sessions.list_by_state(tenant_id, state, limit=1)
            for state in states or SessionState
            if state is not SessionState.PURGED
        )

    def _record_skipped_request(
        self, tenant_id: TenantId, session_id: SessionId, actor: str
    ) -> None:
        """Constancia, sin datos personales, de que el pedido de borrado no tocó el expediente."""
        audit = PendingAudit(self._c.sessions, tenant_id, session_id)
        audit.append(
            EventType.PURGE_REQUESTED,
            actor=actor,
            attributes={"outcome": "skipped", "code": RESTRICTED_CODE},
        )
        audit.flush()

    def _seal(
        self, tenant_id: TenantId, session: OnboardingSession, command: PurgeCommand
    ) -> OnboardingSession:
        """`DECIDED -> RETAINED` con su evento; en un simulacro no escribe."""
        sealed = session.seal()
        if command.dry_run:
            return sealed
        audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
        audit.append(
            EventType.RETENTION_APPLIED,
            actor=command.principal,
            attributes={"retention_state": str(SessionState.RETAINED)},
        )
        audit.commit(sealed, expected_version=session.version)
        return sealed

    def _minimize(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        actor: str,
        now: datetime,
        purgeable_from: datetime | None,
        code: str,
    ) -> tuple[int, bool]:
        """Restringe el expediente bajo retención y borra solo su biometría. Repetible.

        Devuelve cuántos objetos se borraron y si el borrado quedó completo. El documento, los
        datos cifrados y las evidencias no se tocan.
        """
        audit = PendingAudit(self._c.sessions, tenant_id, session.session_id)
        if session.state is not SessionState.BLOCKED:
            blocked = session.restrict_for_erasure(now)
            audit.append(
                EventType.PURGE_REQUESTED,
                actor=actor,
                attributes={"previous_state": str(session.state)},
            )
            audit.append(
                EventType.RETENTION_APPLIED,
                actor=actor,
                attributes={
                    "code": code,
                    "purgeable_from": purgeable_from.isoformat() if purgeable_from else None,
                },
            )
            # Primero el guardado con versión: desde aquí nadie decide ni reabre el expediente.
            audit.commit(blocked, expected_version=session.version)
            session = blocked
        # Si el borrado falla, lanza: la constancia de abajo solo se escribe si ocurrió.
        deleted = sum(
            self._c.storage.delete_session_slot(tenant_id, session.session_id, slot)
            for slot in BIOMETRIC_SLOTS
        )
        if not self._seal_uploads(tenant_id, session, _SEALED_BIOMETRIC_SLOTS):
            return deleted, False
        if "biometrics_erased_at" not in session.attributes:
            audit.append(
                EventType.SESSION_STATE_CHANGED,
                actor=actor,
                attributes={
                    "previous_state": str(session.state),
                    "state": str(session.state),
                    "reason": "biometrics_erased",
                },
            )
            audit.commit(session.without_biometrics(now), expected_version=session.version)
        return deleted, True

    def _seal_uploads(
        self, tenant_id: TenantId, session: Any, slots: tuple[ArtifactSlot, ...] | None = None
    ) -> bool:
        """Sella las claves entregadas (o las de `slots`); `False` si alguna quedó sin sellar."""
        sealed = True
        for key in session.upload_keys_to_seal(slots):
            try:
                self._c.storage.seal_upload(tenant_id, key)
            except Exception as exc:
                sealed = False
                _logger.warning(
                    "clave de subida sin sellar",
                    code=str(getattr(exc, "code", type(exc).__name__)),
                )
        return sealed

    def _erase_derived_data(self, tenant_id: TenantId, session_id: SessionId) -> None:
        """Atributos cifrados de idempotencia y casos de revisión de una sesión. Repetible."""
        # El puerto de idempotencia no borra entradas: se sobrescriben los atributos.
        self._c.idempotency.record_result(
            tenant_id, CLAIMS_SCOPE, session_id.value, {"encrypted": None}
        )
        self._c.human_review.discard_session_cases(tenant_id, session_id)


def _orphaned(record: Mapping[str, Any], now: datetime) -> bool:
    """`True` si el `closing` es tan antiguo que quien lo guardó ya no puede estar en curso."""
    closing_at = datetime.fromisoformat(str(record["closing_at"]))
    return now - closing_at >= CLOSING_ORPHAN_AFTER


def _offboarding_failed(result: PurgeResult, exc: Exception) -> PurgeResult:
    """La baja queda sin completar sin perder lo que el barrido ya hizo."""
    code = str(getattr(exc, "code", type(exc).__name__))
    _logger.error("la baja del comercio no se pudo completar", code=code)
    return replace(result, offboarding_error=code)


def _merge_results(first: PurgeResult, second: PurgeResult) -> PurgeResult:
    """Une el barrido con la purga de lo no decidido que precede al cierre de una baja."""
    return replace(
        first,
        sessions_purged=(*first.sessions_purged, *second.sessions_purged),
        objects_deleted=first.objects_deleted + second.objects_deleted,
        records_deleted=first.records_deleted + second.records_deleted,
        skipped_blocked=tuple(dict.fromkeys((*first.skipped_blocked, *second.skipped_blocked))),
        skipped_purged=(*first.skipped_purged, *second.skipped_purged),
        failed=tuple(dict.fromkeys((*first.failed, *second.failed))),
        retained=(*first.retained, *second.retained),
        key_withheld=second.key_withheld,
        failure_reasons=(*first.failure_reasons, *second.failure_reasons),
        scan_limit_reached=first.scan_limit_reached or second.scan_limit_reached,
    )


def _still_waiting(session: OnboardingSession, cutoff: datetime) -> bool:
    """`True` si venció por trabado hace menos de lo que se espera para purgar."""
    try:
        stalled_at = session.stalled_at
    except ValidationError:
        return False  # pasa como candidata: la purga la informa en `failed`.
    return stalled_at is not None and stalled_at > cutoff


def _is_unnotified(session: OnboardingSession, now: datetime) -> bool:
    """`True` si es un expediente antiguo del que el comercio no avisó el fin de la relación."""
    return (
        session.state in {SessionState.RETAINED, SessionState.BLOCKED}
        and "relationship_ended_at" not in session.attributes
        and now - session.created_at > timedelta(days=UNNOTIFIED_ALERT_DAYS)
    )


def _warn_unnotified(session_ids: list[str]) -> None:
    """Avisa con la cantidad y los identificadores de sesión, sin datos del titular."""
    for start in range(0, len(session_ids), _IDS_PER_WARNING):
        _logger.warning(
            "expedientes sin aviso de fin de relación",
            unnotified=len(session_ids),
            session_ids=session_ids[start : start + _IDS_PER_WARNING],
        )


__all__ = [
    "BIOMETRIC_SLOTS",
    "CLAIMS_SCOPE",
    "CLOSING_ORPHAN_AFTER",
    "INCOMPLETE_STATES",
    "OFFBOARDING_MIN_AGE",
    "OFFBOARDING_SCOPE",
    "PURGE_LOCK_RESOURCE",
    "RESTRICTED_CODE",
    "RETENTION_ACTIVE_CODE",
    "RETENTION_UNEVALUATED_CODE",
    "STALLED_AT_INVALID_CODE",
    "PurgeCommand",
    "PurgeResult",
    "PurgeTenantData",
]
