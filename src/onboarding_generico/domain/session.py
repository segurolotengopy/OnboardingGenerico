"""Agregado `OnboardingSession`: máquina de estados e invariantes.

La sesión es la **raíz de agregación transaccional**. Todo lo que cambia
dentro de ella cambia bajo su bloqueo optimista (`version`).

Las transiciones válidas se declaran en `ALLOWED_TRANSITIONS`, que es una
transcripción directa del diagrama de estados del doc 03 §3. Cualquier
transición no declarada lanza `InvalidStateTransitionError`: no existe una
ruta silenciosa entre estados.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..errors import DomainError, InvalidStateTransitionError, ValidationError
from .document_region import BoundingBox
from .enums import (
    ArtifactSlot,
    Capability,
    DataClass,
    DocumentType,
    SessionState,
    StepState,
)
from .value_objects import (
    Artifact,
    Evidence,
    FlowSpecRef,
    ObjectRef,
    ProviderRef,
    SessionId,
    SubjectRef,
    TenantId,
    utc_now,
)

#: Sujeto de la marca de purga: sustituye al seudónimo del titular, que es un dato personal.
PURGED_SUBJECT: str = "purged"

#: Transiciones permitidas de la sesión (doc 03 §3).
ALLOWED_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.CREATED: frozenset(
        {SessionState.COLLECTING, SessionState.EXPIRED, SessionState.CANCELLED}
    ),
    SessionState.COLLECTING: frozenset(
        {
            SessionState.COLLECTING,
            SessionState.PROCESSING,
            SessionState.EXPIRED,
            SessionState.ABANDONED,
            SessionState.CANCELLED,
        }
    ),
    SessionState.PROCESSING: frozenset(
        {
            SessionState.AWAITING_SUBJECT,
            SessionState.PENDING_REVIEW,
            SessionState.DECIDED,
            SessionState.FAILED,
            SessionState.EXPIRED,
            SessionState.CANCELLED,
        }
    ),
    SessionState.AWAITING_SUBJECT: frozenset(
        {SessionState.PROCESSING, SessionState.EXPIRED, SessionState.CANCELLED}
    ),
    SessionState.PENDING_REVIEW: frozenset(
        {SessionState.IN_REVIEW, SessionState.EXPIRED, SessionState.CANCELLED}
    ),
    SessionState.IN_REVIEW: frozenset(
        {
            SessionState.PENDING_REVIEW,
            SessionState.PROCESSING,
            SessionState.DECIDED,
            SessionState.EXPIRED,
            SessionState.CANCELLED,
        }
    ),
    SessionState.FAILED: frozenset(
        {
            SessionState.PROCESSING,
            SessionState.DECIDED,
            SessionState.EXPIRED,
            SessionState.CANCELLED,
        }
    ),
    SessionState.DECIDED: frozenset({SessionState.RETAINED}),
    SessionState.RETAINED: frozenset({SessionState.BLOCKED, SessionState.PURGED}),
    SessionState.BLOCKED: frozenset({SessionState.RETAINED, SessionState.PURGED}),
    SessionState.EXPIRED: frozenset({SessionState.PURGED}),
    SessionState.ABANDONED: frozenset({SessionState.PURGED}),
    SessionState.CANCELLED: frozenset({SessionState.PURGED}),
    SessionState.PURGED: frozenset(),
}

#: Estados terminales del proceso: no admiten nuevos pasos ni artefactos (I4).
TERMINAL_STATES: frozenset[SessionState] = frozenset(
    {
        SessionState.DECIDED,
        SessionState.RETAINED,
        SessionState.BLOCKED,
        SessionState.EXPIRED,
        SessionState.ABANDONED,
        SessionState.CANCELLED,
        SessionState.PURGED,
    }
)

#: Estados sin decisión: una solicitud de supresión los cancela y los purga.
UNDECIDED_STATES: tuple[SessionState, ...] = (
    SessionState.CREATED,
    SessionState.COLLECTING,
    SessionState.PROCESSING,
    SessionState.AWAITING_SUBJECT,
    SessionState.PENDING_REVIEW,
    SessionState.IN_REVIEW,
    SessionState.FAILED,
)

#: Estados desde los que una sesión vence (doc 03 §3): captura sin terminar ni decidir.
EXPIRABLE_STATES: frozenset[SessionState] = frozenset(
    {SessionState.CREATED, SessionState.COLLECTING, SessionState.AWAITING_SUBJECT}
)

#: Estados sin decisión que no vencen por la fecha de la sesión: vencen si se traban.
STALLED_STATES: frozenset[SessionState] = frozenset(
    {
        SessionState.PROCESSING,
        SessionState.PENDING_REVIEW,
        SessionState.IN_REVIEW,
        SessionState.FAILED,
    }
)

#: Tiempo sin movimiento a partir del cual un trámite de `STALLED_STATES` vence.
STALLED_AFTER: timedelta = timedelta(days=30)

#: Estados terminales de un paso.
STEP_TERMINAL_STATES: frozenset[StepState] = frozenset(
    {
        StepState.SUCCEEDED,
        StepState.NEGATIVE,
        StepState.INCONCLUSIVE,
        StepState.FAILED,
        StepState.SKIPPED,
    }
)

#: Estados terminales de un paso que satisfacen una dependencia (I2).
STEP_SATISFYING_STATES: frozenset[StepState] = frozenset(
    {StepState.SUCCEEDED, StepState.NEGATIVE, StepState.SKIPPED}
)


#: Direcciones de subida nuevas que se entregan por ranura y por sesión. Las de la creación
#: de la sesión no cuentan.
MAX_UPLOAD_REQUESTS = 5

#: La zona de los campos del documento se guarda en enteros: diezmilésimas de la imagen.
_AREA_SCALE = 10_000


#: Capacidades que algún caso de uso ejecuta. Un paso abierto de otra capacidad nadie lo
#: cerrará, así que no cuenta como alcanzable (ver `OnboardingSession.is_reachable`).
EXECUTABLE_CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.DOCUMENT_ALIGNMENT,
        Capability.OCR_DOCUMENT,
        Capability.EXTRACTION_SEMANTIC,
        Capability.MRZ_PARSE,
        Capability.VALIDATION_CROSSFIELD,
        Capability.BIOMETRICS_LIVENESS,
        Capability.BIOMETRICS_FACEMATCH,
    }
)


_DOCUMENT_CAPABILITIES: frozenset[Capability] = frozenset(
    {
        Capability.DOCUMENT_ALIGNMENT,
        Capability.OCR_DOCUMENT,
        Capability.EXTRACTION_SEMANTIC,
        Capability.MRZ_PARSE,
        Capability.VALIDATION_CROSSFIELD,
    }
)


@dataclass(frozen=True, slots=True)
class Step:
    """Paso de la sesión. Inmutable: avanzar produce una copia nueva."""

    step_id: str
    capability: Capability
    depends_on: tuple[str, ...] = ()
    state: StepState = StepState.PENDING
    provider: ProviderRef | None = None
    attempts: int = 0
    required: bool = True
    evidence_id: str | None = None
    error_code: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def is_terminal(self) -> bool:
        return self.state in STEP_TERMINAL_STATES

    @property
    def satisfies_dependency(self) -> bool:
        return self.state in STEP_SATISFYING_STATES


@dataclass(frozen=True, slots=True)
class OnboardingSession:
    """Raíz de agregación de la sesión de onboarding."""

    session_id: SessionId
    tenant_id: TenantId
    subject: SubjectRef
    country: str
    document_type: DocumentType
    tier: str
    spec_ref: FlowSpecRef
    state: SessionState = SessionState.CREATED
    version: int = 0
    created_at: datetime = field(default_factory=utc_now)
    expires_at: datetime | None = None
    steps: tuple[Step, ...] = ()
    artifacts: tuple[Artifact, ...] = ()
    evidences: tuple[Evidence, ...] = ()
    external_ref: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict)

    # -- Consultas --------------------------------------------------------

    def step(self, step_id: str) -> Step:
        for candidate in self.steps:
            if candidate.step_id == step_id:
                return candidate
        raise DomainError("paso inexistente en la sesión", step_id=step_id)

    def has_step(self, step_id: str) -> bool:
        return any(candidate.step_id == step_id for candidate in self.steps)

    def has_open_step(self, capability: Capability) -> bool:
        """`True` si hay un paso de esa capacidad que todavía no cerró."""
        return any(s.capability is capability and not s.is_terminal for s in self.steps)

    def artifact(self, slot: ArtifactSlot) -> Artifact | None:
        for candidate in self.artifacts:
            if candidate.slot is slot:
                return candidate
        return None

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def pending_steps(self) -> tuple[Step, ...]:
        return tuple(s for s in self.steps if not s.is_terminal)

    def is_expired(self, *, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or utc_now()) >= self.expires_at

    def is_overdue(self, *, now: datetime | None = None) -> bool:
        """`True` si la sesión venció y todavía no se la marcó `EXPIRED`."""
        return self.state in EXPIRABLE_STATES and self.is_expired(now=now)

    def is_stalled(self, last_movement: datetime, *, now: datetime) -> bool:
        """`True` si es un trámite sin decisión y sin movimiento desde hace `STALLED_AFTER`."""
        return self.state in STALLED_STATES and now - last_movement >= STALLED_AFTER

    def assert_not_expired(self, *, now: datetime | None = None) -> None:
        """Rechaza operar sobre una sesión vencida, la haya marcado el barrido o no."""
        if self.state is SessionState.EXPIRED or self.is_overdue(now=now):
            raise DomainError(
                "la sesión venció: hay que iniciar un onboarding nuevo", state=str(self.state)
            )

    @property
    def document_image(self) -> ObjectRef | None:
        """Anverso que leyeron y validaron los pasos del documento; `None` si no hay ninguno.

        Una sesión guardada antes de que existiera este dato, con el documento ya leído, no lo
        tiene: no admite el cotejo y vence. No hay datos reales, así que no hay migración.
        """
        image = self.attributes.get("document_image")
        return ObjectRef(**image) if isinstance(image, Mapping) else None

    @property
    def document_text_area(self) -> BoundingBox | None:
        """Zona de los campos leídos en el anverso aceptado; `None` si falta o está mal formada."""
        area = self.attributes.get("document_text_area")
        if not isinstance(area, list | tuple) or len(area) != 4:
            return None
        # Acotado antes de dividir: un entero enorme haría fallar la conversión a flotante.
        if not all(type(side) is int and abs(side) <= 2 * _AREA_SCALE for side in area):
            return None
        return BoundingBox(*(side / _AREA_SCALE for side in area))

    @property
    def relationship_ended_at(self) -> datetime | None:
        """Fin de la relación comercial (ISO 8601 con zona); `None` si no está registrado.

        Lo registra el aviso del comercio (`with_relationship_end`): sin él, el plazo de
        retención no vence.
        """
        raw = self.attributes.get("relationship_ended_at")
        if raw is None:
            return None
        try:
            moment = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            moment = None
        if moment is None or moment.tzinfo is None:
            raise ValidationError(
                "fecha de fin de relación inválida", field="relationship_ended_at"
            )
        return moment

    @property
    def stalled_at(self) -> datetime | None:
        """Cuándo venció por trabado (ISO 8601 con zona); `None` si no venció así."""
        raw = self.attributes.get("stalled_at")
        if raw is None:
            return None
        try:
            moment = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            moment = None
        if moment is None or moment.tzinfo is None:
            raise ValidationError("fecha de vencimiento por trabado inválida", field="stalled_at")
        return moment

    @property
    def is_claimed_for_purge(self) -> bool:
        """`True` si una purga reservó el expediente: sus objetos pueden estar borrándose."""
        return self.attributes.get("purge_claimed") is True

    @property
    def back_steps(self) -> frozenset[str]:
        """Pasos de lectura que se hacen sobre el dorso, según el flujo."""
        return frozenset(self.attributes.get("back_steps", ()))

    def waits_for_back(self, step_id: str) -> bool:
        """`True` si el paso lee el dorso o depende de uno que lo lee, directa o transitivamente."""
        return step_id in self.back_steps or any(
            self.waits_for_back(d) for d in self.step(step_id).depends_on
        )

    def upload_slot(self, slot: ArtifactSlot) -> Mapping[str, Any] | None:
        """Tipos y tamaño máximo de la ranura según el flujo; `None` si no la declara."""
        policy = self.attributes.get("upload_slots", {}).get(str(slot))
        return policy if isinstance(policy, Mapping) else None

    def upload_requests(self, slot: ArtifactSlot) -> int:
        """Direcciones nuevas entregadas para la ranura."""
        return len(self.attributes.get("upload_keys", {}).get(str(slot), ()))

    def is_issued_upload(self, slot: ArtifactSlot, key: str) -> bool:
        """`True` si el sistema entregó `key` (sin prefijo de inquilino) para la ranura."""
        if self.upload_slot(slot) is None:
            return False
        first = f"sessions/{self.session_id.value}/{slot}"
        return key == first or key in self.attributes.get("upload_keys", {}).get(str(slot), ())

    def upload_keys_to_seal(self, slots: tuple[ArtifactSlot, ...] | None = None) -> tuple[str, ...]:
        """Todas las claves de subida entregadas para la sesión, usadas o no.

        Una sesión sin registro de ranuras (anterior a él) sella las claves iniciales de las
        ranuras que un cliente puede cargar. Con `slots`, solo las claves de esas ranuras.
        """
        declared = self.attributes.get("upload_slots") or (
            ArtifactSlot.DOC_FRONT,
            ArtifactSlot.DOC_BACK,
            ArtifactSlot.SELFIE,
        )
        wanted = None if slots is None else {str(slot) for slot in slots}
        keys = [
            f"sessions/{self.session_id.value}/{slot}"
            for slot in declared
            if wanted is None or str(slot) in wanted
        ]
        for name, issued in self.attributes.get("upload_keys", {}).items():
            if wanted is None or name in wanted:
                keys.extend(issued)
        return tuple(keys)

    def uploads_exhausted(self, slot: ArtifactSlot) -> bool:
        return str(slot) in self.attributes.get("exhausted_slots", ())

    def is_upload_closed(self, slot: ArtifactSlot) -> bool:
        """`True` si la ranura ya está aceptada o cerrada: no admite otra captura."""
        if slot is ArtifactSlot.DOC_FRONT:
            return self.document_image is not None
        if slot is ArtifactSlot.DOC_BACK:
            return bool(self.back_steps) and all(self.step(i).is_terminal for i in self.back_steps)
        if slot is ArtifactSlot.SELFIE:
            liveness = Capability.BIOMETRICS_LIVENESS
            declared = any(s.capability is liveness for s in self.steps)
            return declared and not self.has_open_step(liveness)
        return False

    def steps_blocked_by(self, slot: ArtifactSlot) -> tuple[str, ...]:
        """Pasos abiertos que ya no pueden completarse si la ranura no admite más capturas."""
        if slot is ArtifactSlot.DOC_FRONT:
            blocked = {
                s.step_id
                for s in self.steps
                if s.capability in _DOCUMENT_CAPABILITIES
                or s.capability is Capability.BIOMETRICS_FACEMATCH
            }
        elif slot is ArtifactSlot.DOC_BACK and self.back_steps:
            # La validación cruzada espera la MRZ del dorso aunque no dependa de ella.
            blocked = {
                s.step_id
                for s in self.steps
                if self.waits_for_back(s.step_id)
                or s.capability is Capability.VALIDATION_CROSSFIELD
            }
        elif slot is ArtifactSlot.SELFIE:
            biometrics = {Capability.BIOMETRICS_LIVENESS, Capability.BIOMETRICS_FACEMATCH}
            blocked = {s.step_id for s in self.steps if s.capability in biometrics}
        else:
            blocked = set()
        return tuple(s.step_id for s in self.steps if s.step_id in blocked and not s.is_terminal)

    def has_pending_document_dependency(self, step_id: str) -> bool:
        """`True` si el paso espera un paso del documento que la persona todavía puede cerrar."""
        return any(
            (self.step(d).capability in _DOCUMENT_CAPABILITIES and self.is_reachable(d))
            or self.has_pending_document_dependency(d)
            for d in self.step(step_id).depends_on
        )

    def can_run(self, step_id: str) -> bool:
        """Invariante I2: un paso solo corre si todas sus dependencias cerraron bien."""
        target = self.step(step_id)
        if target.is_terminal:
            return False
        for dependency_id in target.depends_on:
            if not self.step(dependency_id).satisfies_dependency:
                return False
        return True

    def is_liveness_being_evaluated(
        self, *, within: timedelta, now: datetime | None = None
    ) -> bool:
        """`True` si la prueba de vida se consumió hace menos de `within` y sigue en evaluación.

        Es la ventana en la que `is_reachable` ya no la ve alcanzable (usada y sin liberar)
        pero el resultado todavía puede llegar: los pasos de prueba de vida y de comparación
        facial siguen abiertos (se cierran juntos, en el guardado final). Una atadura sin
        `consumed_at`, anterior a ese dato, no cuenta como evaluación en curso.
        """
        binding = self.attributes.get("liveness")
        if (
            not isinstance(binding, Mapping)
            or binding.get("consumed") is not True
            or binding.get("released") is True
            or not self.has_open_step(Capability.BIOMETRICS_LIVENESS)
            or not (
                self.has_open_step(Capability.BIOMETRICS_FACEMATCH)
                # Cerrar una ranura puede cerrar el cotejo con la prueba todavía en curso.
                or self.attributes.get("exhausted_slots")
            )
        ):
            return False
        consumed_at = binding.get("consumed_at")
        if not isinstance(consumed_at, str):
            return False
        return (now or utc_now()) - datetime.fromisoformat(consumed_at) < within

    def is_reachable(self, step_id: str) -> bool:
        """`True` si el paso está abierto y la persona todavía puede completarlo.

        Un paso abierto es alcanzable si cada dependencia ya lo satisface o es a su vez
        alcanzable. Una dependencia terminal que no satisface (`INCONCLUSIVE`, `FAILED`)
        lo deja sin salida. Tampoco lo es un paso de una capacidad que ningún caso de uso
        ejecuta, ni la prueba de vida con la atadura usada y sin liberar: no se puede
        crear otra.
        """
        return self._is_reachable(step_id, frozenset())

    def reachable_required_steps(self) -> tuple[str, ...]:
        """Identificadores de los pasos requeridos abiertos que todavía se pueden completar."""
        return tuple(s.step_id for s in self.steps if s.required and self.is_reachable(s.step_id))

    def _is_reachable(self, step_id: str, visiting: frozenset[str]) -> bool:
        target = self.step(step_id)
        if target.is_terminal or step_id in visiting:
            return False
        if target.capability not in EXECUTABLE_CAPABILITIES:
            return False
        if target.capability is Capability.BIOMETRICS_LIVENESS:
            binding = self.attributes.get("liveness")
            if (
                isinstance(binding, Mapping)
                and binding.get("consumed") is True
                and binding.get("released") is not True
            ):
                return False
        for dependency_id in target.depends_on:
            dependency = self.step(dependency_id)
            if dependency.satisfies_dependency:
                continue
            if not self._is_reachable(dependency_id, visiting | {step_id}):
                return False
        return True

    def ready_steps(self) -> tuple[Step, ...]:
        """Pasos cuyas dependencias ya están satisfechas."""
        return tuple(s for s in self.steps if not s.is_terminal and self.can_run(s.step_id))

    # -- Comandos ---------------------------------------------------------

    @classmethod
    def start(
        cls,
        *,
        tenant_id: TenantId,
        subject: SubjectRef,
        country: str,
        document_type: DocumentType,
        tier: str,
        spec_ref: FlowSpecRef,
        steps: tuple[Step, ...],
        ttl_seconds: int,
        external_ref: str | None = None,
        session_id: SessionId | None = None,
        now: datetime | None = None,
    ) -> OnboardingSession:
        """Crea la sesión en estado `CREATED` con su plan de pasos congelado."""
        if not steps:
            raise ValidationError("una sesión exige al menos un paso", field="steps")
        _assert_acyclic(steps)
        moment = now or utc_now()
        return cls(
            session_id=session_id or SessionId.generate(),
            tenant_id=tenant_id,
            subject=subject,
            country=country,
            document_type=document_type,
            tier=tier,
            spec_ref=spec_ref,
            state=SessionState.CREATED,
            version=1,
            created_at=moment,
            expires_at=moment + timedelta(seconds=ttl_seconds),
            steps=steps,
            external_ref=external_ref,
        )

    def transition_to(self, target: SessionState) -> OnboardingSession:
        """Aplica una transición de estado, validándola contra la máquina."""
        allowed = ALLOWED_TRANSITIONS.get(self.state, frozenset())
        if target not in allowed:
            raise InvalidStateTransitionError(str(self.state), str(target))
        return replace(self, state=target, version=self.version + 1)

    def register_artifact(self, artifact: Artifact) -> OnboardingSession:
        """Añade o reemplaza un artefacto por su ranura.

        Invariante I4: una sesión terminal no admite artefactos nuevos.
        """
        self._assert_mutable("registrar artefacto")
        if self.state not in {
            SessionState.CREATED,
            SessionState.COLLECTING,
            SessionState.AWAITING_SUBJECT,
        }:
            raise DomainError(
                "solo se aceptan artefactos durante la captura",
                state=str(self.state),
            )
        remaining = tuple(a for a in self.artifacts if a.slot is not artifact.slot)
        state = SessionState.COLLECTING if self.state is SessionState.CREATED else self.state
        return replace(
            self,
            artifacts=(*remaining, artifact),
            state=state,
            version=self.version + 1,
        )

    def bind_document_image(
        self, ref: ObjectRef, text_area: BoundingBox | None = None
    ) -> OnboardingSession:
        """Liga a la sesión el anverso aceptado: es la única candidata del cotejo facial.

        Se liga una sola vez. Se guarda la referencia completa (con su `sha256`), no la
        ranura: un envío posterior no puede cambiar contra qué se compara. La zona de los campos
        leídos (`text_area`) se guarda en el mismo acto, en diezmilésimas y sin texto.
        """
        self._assert_mutable("ligar la imagen del documento")
        if self.document_image is not None:
            raise DomainError("el documento ya fue aceptado: no se admite otro anverso")
        image = {
            "uri": ref.uri,
            "bucket": ref.bucket,
            "key": ref.key,
            "sha256": ref.sha256,
            "size_bytes": ref.size_bytes,
            "content_type": ref.content_type,
        }
        attributes = {**self.attributes, "document_image": image}
        if text_area is not None:
            sides = (text_area.left, text_area.top, text_area.width, text_area.height)
            attributes["document_text_area"] = [round(side * _AREA_SCALE) for side in sides]
        return replace(
            self,
            attributes=attributes,
            version=self.version + 1,
        )

    def with_capture_policy(
        self, upload_slots: Mapping[str, Mapping[str, Any]], back_steps: tuple[str, ...]
    ) -> OnboardingSession:
        """Fija al crear la sesión qué se puede cargar y qué pasos leen el dorso.

        Se congela con la sesión: republicar el flujo no cambia las sesiones en curso.
        """
        return replace(
            self,
            attributes={
                **self.attributes,
                "upload_slots": dict(upload_slots),
                "back_steps": list(back_steps),
            },
        )

    def record_upload_key(self, slot: ArtifactSlot, key: str) -> OnboardingSession:
        """Anota una clave nueva entregada para la ranura, hasta `MAX_UPLOAD_REQUESTS`."""
        self._assert_mutable("pedir otra dirección de subida")
        if self.upload_requests(slot) >= MAX_UPLOAD_REQUESTS:
            raise DomainError("se agotaron las direcciones de subida de la ranura", slot=str(slot))
        issued = self.attributes.get("upload_keys", {})
        keys = {**issued, str(slot): [*issued.get(str(slot), ()), key]}
        return replace(
            self,
            attributes={**self.attributes, "upload_keys": keys},
            version=self.version + 1,
        )

    def mark_uploads_exhausted(self, slot: ArtifactSlot) -> OnboardingSession:
        """Deja la ranura cerrada de forma definitiva."""
        self._assert_mutable("cerrar la ranura")
        exhausted = [*self.attributes.get("exhausted_slots", ()), str(slot)]
        return replace(
            self,
            attributes={**self.attributes, "exhausted_slots": exhausted},
            version=self.version + 1,
        )

    def bind_liveness_session(
        self, provider_session_id: str, provider_id: str
    ) -> OnboardingSession:
        """Ata a la sesión la prueba de vida creada para ella.

        Volver a atar reemplaza la atadura anterior: es el reintento legítimo
        cuando la sesión del proveedor venció o el titular abandonó el reto. Una
        prueba ya usada y sin liberar bloquea la siguiente: o se está evaluando, o
        terminó en un rechazo que no llegó a guardarse.
        """
        self._assert_mutable("atar la prueba de vida")
        current = self.attributes.get("liveness")
        if (
            isinstance(current, Mapping)
            and current.get("consumed") is not False
            and current.get("released") is not True
        ):
            raise DomainError("la prueba de vida anterior ya se usó y no admite repetición")
        if not provider_session_id or not provider_id:
            raise ValidationError(
                "la prueba de vida exige identificador y proveedor", field="liveness_session_id"
            )
        binding = {
            "provider_session_id": provider_session_id,
            "provider_id": provider_id,
            "consumed": False,
        }
        return replace(
            self, attributes={**self.attributes, "liveness": binding}, version=self.version + 1
        )

    def consume_liveness_session(
        self, provider_session_id: str | None, *, now: datetime | None = None
    ) -> OnboardingSession:
        """Marca como usada la prueba de vida atada a esta sesión (uso único).

        Falta, no coincide o ya se usó: el mismo error, sin el identificador,
        para no darle al cliente un oráculo sobre cuál de los casos ocurrió.
        """
        self._assert_mutable("consumir la prueba de vida")
        binding = self.attributes.get("liveness")
        if (
            not provider_session_id
            or not isinstance(binding, Mapping)
            or binding.get("provider_session_id") != provider_session_id
            or binding.get("consumed") is not False
        ):
            raise ValidationError(
                "la prueba de vida no es válida para este onboarding", field="liveness_session_id"
            )
        consumed_at = (now or utc_now()).astimezone(UTC).isoformat()
        return replace(
            self,
            attributes={
                **self.attributes,
                "liveness": {**binding, "consumed": True, "consumed_at": consumed_at},
            },
            version=self.version + 1,
        )

    def release_liveness_session(self, provider_session_id: str) -> OnboardingSession:
        """Permite crear otra prueba de vida: la usada no terminó en un rechazo.

        No la vuelve utilizable (`consumed` no cambia). Si la atadura es otra o no se
        usó, devuelve la sesión sin cambios.
        """
        self._assert_mutable("liberar la prueba de vida")
        binding = self.attributes.get("liveness")
        if (
            not isinstance(binding, Mapping)
            or binding.get("provider_session_id") != provider_session_id
            or binding.get("consumed") is not True
        ):
            return self
        return replace(
            self,
            attributes={**self.attributes, "liveness": {**binding, "released": True}},
            version=self.version + 1,
        )

    def start_step(
        self, step_id: str, provider: ProviderRef, *, now: datetime | None = None
    ) -> OnboardingSession:
        """Marca un paso como `RUNNING`, validando la invariante I2."""
        self._assert_mutable("iniciar paso")
        if not self.can_run(step_id):
            raise DomainError(
                "el paso tiene dependencias sin satisfacer (invariante I2)",
                step_id=step_id,
            )
        target = self.step(step_id)
        updated = replace(
            target,
            state=StepState.RUNNING,
            provider=provider,
            attempts=target.attempts + 1,
            started_at=now or utc_now(),
        )
        return self._with_step(updated)

    def complete_step(
        self,
        step_id: str,
        *,
        state: StepState,
        evidence: Evidence | None = None,
        error_code: str | None = None,
        now: datetime | None = None,
    ) -> OnboardingSession:
        """Cierra un paso en un estado terminal y sella su evidencia (I3)."""
        self._assert_mutable("cerrar paso")
        if state not in STEP_TERMINAL_STATES:
            raise DomainError("estado de cierre no terminal", step_id=step_id, state=str(state))
        target = self.step(step_id)
        updated = replace(
            target,
            state=state,
            evidence_id=evidence.evidence_id if evidence else target.evidence_id,
            error_code=error_code,
            finished_at=now or utc_now(),
        )
        session = self._with_step(updated)
        if evidence is not None:
            session = replace(session, evidences=(*session.evidences, evidence))
        return session

    def begin_processing(self) -> OnboardingSession:
        """`COLLECTING -> PROCESSING` cuando los artefactos están completos."""
        return self.transition_to(SessionState.PROCESSING)

    def require_subject_action(self) -> OnboardingSession:
        """`PROCESSING -> AWAITING_SUBJECT`: recaptura o reto adicional."""
        return self.transition_to(SessionState.AWAITING_SUBJECT)

    def seal(self) -> OnboardingSession:
        """`DECIDED -> RETAINED`: cierra el expediente y abre la custodia legal."""
        return self.transition_to(SessionState.RETAINED)

    def block(self) -> OnboardingSession:
        """Limitación del tratamiento (art. 18 GDPR). **No es un borrado.**"""
        return self.transition_to(SessionState.BLOCKED)

    def restrict_for_erasure(self, now: datetime) -> OnboardingSession:
        """`RETAINED -> BLOCKED` ante un pedido de borrado con la retención vigente."""
        blocked = self.transition_to(SessionState.BLOCKED)
        return replace(
            blocked,
            attributes={**self.attributes, "erasure_requested_at": now.isoformat()},
        )

    def without_biometrics(self, now: datetime) -> OnboardingSession:
        """Quita la biometría de un expediente bloqueado; el documento y la evidencia quedan."""
        if self.state is not SessionState.BLOCKED:
            raise DomainError("solo se minimiza un expediente bloqueado", state=str(self.state))
        attributes = {k: v for k, v in self.attributes.items() if k != "liveness"}
        attributes["biometrics_erased_at"] = now.isoformat()
        return replace(
            self,
            artifacts=tuple(a for a in self.artifacts if a.data_class is not DataClass.BIOMETRIC),
            attributes=attributes,
            version=self.version + 1,
        )

    def with_relationship_end(self, ended_at: datetime) -> OnboardingSession:
        """Anota en un expediente decidido el fin de la relación que informó el comercio.

        Qué fecha puede reemplazar a cuál lo decide el caso de uso.
        """
        if self.state not in {SessionState.DECIDED, SessionState.RETAINED, SessionState.BLOCKED}:
            raise DomainError(
                "solo un expediente decidido registra el fin de la relación",
                state=str(self.state),
            )
        if ended_at.tzinfo is None:
            raise ValidationError(
                "fecha de fin de relación inválida", field="relationship_ended_at"
            )
        moment = ended_at.astimezone(UTC).isoformat()
        return replace(
            self,
            attributes={**self.attributes, "relationship_ended_at": moment},
            version=self.version + 1,
        )

    def claim_for_review(self) -> OnboardingSession:
        """Cada asignación avanza la versión, también si la sesión ya estaba en revisión.

        Así quien leyó la sesión antes de una reasignación ya no puede guardar su resolución.
        """
        if self.state is SessionState.IN_REVIEW:
            return replace(self, version=self.version + 1)
        return self.transition_to(SessionState.IN_REVIEW)

    def expire_stalled(self, now: datetime) -> OnboardingSession:
        """Vence un trámite trabado y anota cuándo: el plazo de la purga cuenta desde ahí."""
        if self.state not in STALLED_STATES:
            raise DomainError(
                "solo vence por inactividad un trámite sin decisión", state=str(self.state)
            )
        expired = self.transition_to(SessionState.EXPIRED)
        return replace(
            expired,
            attributes={**self.attributes, "stalled_at": now.astimezone(UTC).isoformat()},
        )

    def claim_for_purge(self) -> OnboardingSession:
        """Reserva la sesión antes de borrar nada: se guarda con la versión leída.

        Sin decisión, la cancela; si ya estaba cerrada, solo avanza la versión. Quien tenga
        una copia anterior ya no puede guardarla. El expediente decidido, que no cambia de
        estado, queda además anotado: quien lo lea después sabe que se está purgando.
        """
        if self.state in UNDECIDED_STATES:
            return self.transition_to(SessionState.CANCELLED)
        attributes = self.attributes
        if self.state in {SessionState.RETAINED, SessionState.BLOCKED}:
            attributes = {**attributes, "purge_claimed": True}
        return replace(self, attributes=attributes, version=self.version + 1)

    def purge(self, *, now: datetime | None = None) -> OnboardingSession:
        """Marca de purga: el registro mínimo del alta, sin datos personales.

        Conserva identificador, inquilino, fechas, versión y los datos de clasificación
        del flujo (país, tipo de documento, nivel y especificación). El sujeto pasa a la
        constante `PURGED_SUBJECT`; la referencia externa, los pasos, los artefactos, las
        evidencias y los atributos desaparecen. Solo queda `purged_at` en los atributos.
        """
        moment = (now or utc_now()).astimezone(UTC)
        return replace(
            self.transition_to(SessionState.PURGED),
            subject=SubjectRef(PURGED_SUBJECT),
            external_ref=None,
            steps=(),
            artifacts=(),
            evidences=(),
            attributes={"purged_at": moment.isoformat()},
        )

    # -- Interno ----------------------------------------------------------

    def _with_step(self, updated: Step) -> OnboardingSession:
        steps = tuple(updated if s.step_id == updated.step_id else s for s in self.steps)
        return replace(self, steps=steps, version=self.version + 1)

    def _assert_mutable(self, action: str) -> None:
        if self.is_terminal:
            raise DomainError(
                f"no se puede {action} en una sesión terminal (invariante I4)",
                state=str(self.state),
            )


def _assert_acyclic(steps: tuple[Step, ...]) -> None:
    """Verifica que el grafo de dependencias es acíclico y está completo."""
    known = {s.step_id for s in steps}
    if len(known) != len(steps):
        raise ValidationError("hay identificadores de paso duplicados", field="steps")
    for step in steps:
        for dependency in step.depends_on:
            if dependency not in known:
                raise ValidationError(
                    "dependencia hacia un paso inexistente",
                    field="depends_on",
                    step_id=step.step_id,
                    missing=dependency,
                )

    state: dict[str, int] = {s.step_id: 0 for s in steps}
    graph = {s.step_id: tuple(s.depends_on) for s in steps}

    def visit(node: str, path: tuple[str, ...]) -> None:
        if state[node] == 1:
            raise ValidationError(
                "ciclo en el grafo de dependencias",
                field="depends_on",
                cycle=[*path, node],
            )
        if state[node] == 2:
            return
        state[node] = 1
        for neighbour in graph[node]:
            visit(neighbour, (*path, node))
        state[node] = 2

    for step in steps:
        visit(step.step_id, ())


def _build_biometric_artifact(
    slot: ArtifactSlot, ref: ObjectRef, purgeable_after_seconds: int, now: datetime | None
) -> Artifact:
    moment = now or utc_now()
    return Artifact(
        slot=slot,
        ref=ref,
        data_class=DataClass.BIOMETRIC,
        captured_at=moment,
        purgeable_from=moment + timedelta(seconds=purgeable_after_seconds),
    )


def build_selfie_artifact(
    ref: ObjectRef, *, purgeable_after_seconds: int = 86_400, now: datetime | None = None
) -> Artifact:
    """Crea el artefacto de selfie con la fecha de purga que exige la I7."""
    return _build_biometric_artifact(ArtifactSlot.SELFIE, ref, purgeable_after_seconds, now)


def build_liveness_reference_artifact(
    ref: ObjectRef, *, purgeable_after_seconds: int = 86_400, now: datetime | None = None
) -> Artifact:
    """Crea el artefacto de la foto de referencia de liveness (biométrico, con purga, I7)."""
    return _build_biometric_artifact(
        ArtifactSlot.LIVENESS_REFERENCE, ref, purgeable_after_seconds, now
    )


def liveness_attempt_ref(provider_session_id: str) -> str:
    """Referencia auditable de una prueba de vida: nunca el identificador ni el token.

    En Rekognition el identificador de la sesión es también el token del cliente, así que
    solo se audita este hash truncado.
    """
    return hashlib.sha256(provider_session_id.encode()).hexdigest()[:16]


__all__ = [
    "ALLOWED_TRANSITIONS",
    "EXPIRABLE_STATES",
    "PURGED_SUBJECT",
    "STALLED_AFTER",
    "STALLED_STATES",
    "STEP_SATISFYING_STATES",
    "STEP_TERMINAL_STATES",
    "TERMINAL_STATES",
    "OnboardingSession",
    "Step",
    "build_liveness_reference_artifact",
    "build_selfie_artifact",
    "liveness_attempt_ref",
]
