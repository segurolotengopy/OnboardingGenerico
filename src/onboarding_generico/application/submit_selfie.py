"""Caso de uso: registrar la selfie, evaluar el liveness y comparar el rostro con el documento.

Orden deliberado: **liveness primero, face match después**. Comparar contra
una imagen que no superó el reto de vivacidad es gastar cómputo y, peor,
producir una similitud alta con una presentación de ataque.

Reglas que este caso de uso hace cumplir:

- El artefacto de selfie es de clase `BIOMETRIC` y exige `purgeable_from`
  (invariante I7): un dato biométrico sin fecha de purga es retención
  indefinida de categoría especial.
- El `liveness_session_id` es obligatorio: debe haberlo creado `StartLiveness` para
  esta misma sesión y solo se acepta una vez (uso único, con bloqueo optimista).
- La comparación facial que decide es la foto de referencia que verificó el proveedor de
  liveness (referencia) contra el anverso que leyeron y validaron los pasos del documento
  (candidata), no contra el último archivo subido. Sin cualquiera de las dos, o si el objeto
  cambió después de leerse, no hay comparación: ni coincidencia ni aprobación.
- La selfie se recibe y se guarda como artefacto biométrico, pero no decide: no se compara.
- Una inyección detectada es terminal: **no se reintenta ni se degrada** a un
  proveedor sin certificación iBeta.
- La similitud en banda gris no fuerza un binario: deriva a revisión humana.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..domain.decision import DecisionThresholds
from ..domain.document_region import FACE_CHECK_CODES, DocumentFaceCheck, check_faces
from ..domain.enums import (
    ArtifactSlot,
    Capability,
    EventType,
    EvidenceKind,
    StepState,
    Verdict,
)
from ..domain.session import (
    OnboardingSession,
    build_liveness_reference_artifact,
    build_selfie_artifact,
    liveness_attempt_ref,
)
from ..domain.value_objects import Evidence, ObjectRef, ProviderRef, SessionId, TenantId
from ..errors import (
    ConcurrencyError,
    DomainError,
    IntegrityError,
    ObjectNotFoundError,
    ValidationError,
)
from ..observability import correlation_scope, get_logger
from ..ports.liveness import LivenessResult
from .pending_audit import PendingAudit
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.submit_selfie")


@dataclass(frozen=True, slots=True)
class SubmitSelfieCommand:
    """Petición de procesamiento biométrico."""

    tenant_id: str
    session_id: str
    object_key: str
    sha256: str
    liveness_session_id: str | None = None
    content_type: str = "image/jpeg"
    size_bytes: int = 0
    principal: str = "svc-requester"
    correlation_id: str | None = None
    purge_after_seconds: int = 86_400


@dataclass(frozen=True, slots=True)
class SubmitSelfieResult:
    """Resultado biométrico, con puntuaciones pero sin imágenes ni embeddings."""

    session_id: str
    state: str
    liveness_score: float
    liveness_passed: bool
    injection_detected: bool
    similarity: float
    matched: bool
    grey_band: bool
    steps: Mapping[str, str]
    evidence_ids: tuple[str, ...]
    #: `True` si la prueba no llegó a evaluarse y la persona puede repetirla.
    liveness_retry_allowed: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "state": self.state,
            "liveness": {
                "score": self.liveness_score,
                "passed": self.liveness_passed,
                "injection_detected": self.injection_detected,
                "retry_allowed": self.liveness_retry_allowed,
            },
            "face_match": {
                "similarity": self.similarity,
                "matched": self.matched,
                "grey_band": self.grey_band,
            },
            "steps": dict(self.steps),
            "evidence_ids": list(self.evidence_ids),
        }


class SubmitSelfie:
    """Ejecuta liveness y comparación facial sobre la sesión."""

    __slots__ = ("_c",)

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: SubmitSelfieCommand) -> SubmitSelfieResult:
        tenant_id = TenantId(command.tenant_id)
        session_id = SessionId(command.session_id)
        with correlation_scope(
            correlation_id=command.correlation_id,
            tenant_id=tenant_id.value,
            session_id=session_id.value,
        ):
            self._c.authorization.assert_authorized(
                command.principal, tenant_id, "session:submit_artifact"
            )
            assert_tenant_operational(self._c, tenant_id)
            session = self._c.sessions.get(tenant_id, session_id)
            session.assert_not_expired()
            provider_session_id = command.liveness_session_id or ""
            # 1. Validar el id sin consumirlo (y antes de mirar el almacén, para
            #    no revelar qué objetos existen a quien envía un id inválido).
            session.consume_liveness_session(provider_session_id)
            if not session.has_open_step(Capability.BIOMETRICS_LIVENESS):
                # Paso ya cerrado: no se admite otra selfie ni otra foto de referencia.
                raise DomainError("la sesión no tiene una prueba de vida pendiente")
            liveness_step = _find_step(session, Capability.BIOMETRICS_LIVENESS)
            if liveness_step is not None and not session.can_run(liveness_step):
                # El paso no puede correr: se rechaza sin consumir el id.
                if session.is_reachable(liveness_step):
                    raise DomainError("el documento debe procesarse antes de la prueba de vida")
                raise DomainError("la prueba de vida ya no puede realizarse en esta sesión")
            face_step = _find_step(session, Capability.BIOMETRICS_FACEMATCH)
            if (
                face_step is not None
                and session.is_reachable(face_step)
                and (
                    session.document_image is None
                    or session.has_pending_document_dependency(face_step)
                )
            ):
                # El cotejo todavía es posible, pero falta aceptar el documento: no se consume.
                raise DomainError("el documento debe procesarse antes de la prueba de vida")
            # 2. Comprobar la selfie y su integridad (I6) sin escribir nada: una
            #    carga ausente no quema el id.
            selfie_ref = self._resolve_selfie(tenant_id, session, command)
            # 3. Uso único: consumir con `expected_version`; de dos envíos
            #    simultáneos con el mismo id solo uno llega a guardar.
            consumed = session.consume_liveness_session(provider_session_id)
            self._c.sessions.save(consumed, expected_version=session.version)
            attempt = _Attempt(provider_session_id)
            try:
                return self._evaluate(tenant_id, session_id, consumed, selfie_ref, attempt, command)
            except Exception:
                # Un fallo técnico no le quita el intento a la persona; un rechazo que no
                # se pudo guardar, sí: si no, bastaría provocar el fallo para repetir.
                if not attempt.rejected and not attempt.saved:
                    self._release_after_failure(
                        tenant_id, session_id, provider_session_id, command.principal
                    )
                raise

    def _evaluate(
        self,
        tenant_id: TenantId,
        session_id: SessionId,
        consumed: OnboardingSession,
        selfie_ref: ObjectRef,
        attempt: _Attempt,
        command: SubmitSelfieCommand,
    ) -> SubmitSelfieResult:
        """Evalúa la prueba de vida ya consumida y cierra los pasos."""
        provider_session_id = attempt.provider_session_id
        attempt_ref = liveness_attempt_ref(provider_session_id)
        # El uso ya quedó guardado: se audita ahora, para que conste aunque el proveedor falle.
        # Los pasos se auditan después del guardado final: lo que no se guardó no se audita.
        audit = PendingAudit(self._c.sessions, tenant_id, session_id)
        audit.append(
            EventType.LIVENESS_SESSION_CONSUMED,
            actor=command.principal,
            attributes={"provider_id": _provider_id(consumed), "attempt": attempt_ref},
        )
        audit.flush()
        # 4. Registrar el artefacto y recién entonces llamar al proveedor.
        self._register_selfie(consumed, selfie_ref, command)
        session = self._c.sessions.get(tenant_id, session_id)
        stored_version = session.version

        steps: dict[str, str] = {}
        evidences: list[Evidence] = []

        # El umbral global es el piso: el inquilino puede exigir más, nunca menos.
        thresholds = DecisionThresholds.from_mapping(self._c.config.get_thresholds(tenant_id))
        liveness = self._c.liveness.get_result(
            tenant_id,
            provider_session_id,
            session_id=session_id,
            threshold=max(self._c.settings.liveness_min_score, thresholds.liveness_min),
        )
        if liveness.retry_allowed and not liveness.injection_detected:
            # La prueba no llegó a evaluarse: ni evidencia, ni comparación, ni foto guardada.
            if liveness.audited_image is not None:
                self._discard_photo(tenant_id, liveness.audited_image)
            session = self._release(tenant_id, session_id, provider_session_id)
            audit.append(
                EventType.LIVENESS_ATTEMPT_VOID,
                actor=command.principal,
                attributes={
                    "attempt": attempt_ref,
                    "reason": "not_evaluated",
                    **liveness.audit_summary(),
                },
            )
            audit.flush()
            _logger.warning("prueba de vida sin evaluar: se puede repetir")
            return SubmitSelfieResult(
                session_id=session_id.value,
                state=str(session.state),
                liveness_score=liveness.score,
                liveness_passed=False,
                injection_detected=False,
                similarity=0.0,
                matched=False,
                grey_band=False,
                steps={},
                evidence_ids=(),
                liveness_retry_allowed=True,
            )
        attempt.rejected = not liveness.passed
        if liveness.audited_image is not None:
            # La foto de referencia ya está en el almacén: se registra con la misma fecha
            # de purga que la selfie, con bloqueo optimista y sin tocar la marca `consumed`.
            self._register_reference(tenant_id, session, liveness.audited_image, command)
            session = self._c.sessions.get(tenant_id, session_id)
            stored_version = session.version

        session = self._run_liveness(session, liveness, command, steps, evidences, audit)

        similarity = 0.0
        matched = False
        grey_band = False
        face_step = _find_step(session, Capability.BIOMETRICS_FACEMATCH)
        blocked = face_step is not None and not session.can_run(face_step)
        # El documento se lee solo si se va a comparar: una falla del almacén en una lectura
        # que no hace falta no debe impedir que se guarde un resultado ya obtenido.
        document = (
            self._unchanged_document(tenant_id, session)
            if liveness.passed and liveness.audited_image is not None and not blocked
            else None
        )
        if liveness.passed and liveness.audited_image is not None and document is not None:
            face = self._run_face_match(
                tenant_id,
                session,
                liveness.audited_image,
                document,
                steps,
                evidences,
                audit,
                command,
            )
            if face is None:
                # El paso no puede correr (dependencias abiertas): no hubo comparación ni rechazo.
                _logger.warning("comparación facial omitida: el paso no puede ejecutarse")
            else:
                similarity, matched, grey_band, attempt.rejected, session = face
        elif liveness.passed and liveness.audited_image is not None and blocked:
            # El documento no permite comparar (lectura dudosa o fallida): no hubo rechazo.
            _logger.warning("comparación facial omitida: el paso no puede ejecutarse")
        elif liveness.passed:
            # Sin foto verificada o sin documento no hay comparación: ni coincidencia ni
            # aprobación.
            attempt.rejected = True
            missing = "reference" if liveness.audited_image is None else "document"
            _logger.warning("liveness superado sin imagen que comparar", missing=missing)
            session = self._record_uncompared(
                session, liveness, f"{missing}_missing", steps, evidences, audit, command
            )
        else:
            _logger.warning(
                "liveness no superado: se omite la comparación facial",
                injection_detected=liveness.injection_detected,
                score=liveness.score,
            )
            # La comparación se omite a propósito: se cierra para que la sesión se pueda decidir.
            session = _skip_step(session, Capability.BIOMETRICS_FACEMATCH)

        if not attempt.rejected and session.has_open_step(Capability.BIOMETRICS_LIVENESS):
            # Superada, pero el paso no pudo cerrar (por ejemplo, falta el documento del que
            # depende): no quedó evidencia, así que hará falta otra prueba de vida.
            session = session.release_liveness_session(provider_session_id)
        # Resultado y auditoría se guardan como un solo acto: si la auditoría falla, la sesión
        # no queda guardada; si `commit` termina, el resultado ya consta y no se libera el intento.
        audit.commit(session, expected_version=stored_version)
        attempt.saved = True
        self._c.telemetry.observe("liveness_score", liveness.score)
        if liveness.passed:
            self._c.telemetry.observe("face_similarity", similarity)

        return SubmitSelfieResult(
            session_id=session_id.value,
            state=str(session.state),
            liveness_score=liveness.score,
            liveness_passed=liveness.passed,
            injection_detected=liveness.injection_detected,
            similarity=similarity,
            matched=matched,
            grey_band=grey_band,
            steps=steps,
            evidence_ids=tuple(e.evidence_id for e in evidences),
        )

    # -- Pasos -------------------------------------------------------------

    def _release(
        self, tenant_id: TenantId, session_id: SessionId, provider_session_id: str
    ) -> OnboardingSession:
        """Guarda que la prueba usada se puede repetir, sobre la versión más reciente."""
        for _ in range(_RELEASE_ATTEMPTS - 1):
            try:
                return self._release_once(tenant_id, session_id, provider_session_id)
            except ConcurrencyError:
                continue  # Otro caso de uso guardó entretanto: se relee y se reintenta.
        return self._release_once(tenant_id, session_id, provider_session_id)

    def _release_once(
        self, tenant_id: TenantId, session_id: SessionId, provider_session_id: str
    ) -> OnboardingSession:
        session = self._c.sessions.get(tenant_id, session_id)
        released = session.release_liveness_session(provider_session_id)
        if released is not session:
            self._c.sessions.save(released, expected_version=session.version)
        return released

    def _release_after_failure(
        self, tenant_id: TenantId, session_id: SessionId, provider_session_id: str, actor: str
    ) -> None:
        """Libera la prueba tras un fallo técnico y la anula en la auditoría.

        Un fallo al liberar o al auditar se avisa en el registro, sin tapar el error original.
        """
        try:
            self._release(tenant_id, session_id, provider_session_id)
            audit = PendingAudit(self._c.sessions, tenant_id, session_id)
            audit.append(
                EventType.LIVENESS_ATTEMPT_VOID,
                actor=actor,
                attributes={
                    "attempt": liveness_attempt_ref(provider_session_id),
                    "reason": "technical_failure",
                },
            )
            audit.flush()
        except Exception:
            _logger.warning("no se pudo liberar la prueba de vida tras un fallo")

    def _resolve_selfie(
        self, tenant_id: TenantId, session: OnboardingSession, command: SubmitSelfieCommand
    ) -> ObjectRef:
        """Comprueba que la selfie está en el almacén y es íntegra. No escribe.

        La clave debe ser la de la ranura `SELFIE` de esta sesión y este inquilino: el
        adaptador elige el depósito por el último segmento, y la selfie vive en el de
        biometría.
        """
        key = _scoped_key(tenant_id, command.object_key)
        issued = key.removeprefix(f"tenants/{tenant_id.value}/")
        if not session.is_issued_upload(ArtifactSlot.SELFIE, issued):
            raise ValidationError(
                "la clave no es la de la selfie de esta sesión: use la URL prefirmada",
                field="object_key",
            )
        ref = ObjectRef.build(
            scheme={"aws": "s3", "gcp": "gs"}.get(self._c.settings.cloud_provider, "mem"),
            bucket=self._c.settings.biometrics_bucket_name,
            key=key,
            sha256=command.sha256,
            size_bytes=command.size_bytes,
            content_type=command.content_type,
        )
        if not self._c.storage.exists(tenant_id, ref):
            raise ValidationError(
                "la selfie no está en el almacén: cárguela con la URL prefirmada",
                field="object_key",
            )
        self._c.storage.get(tenant_id, ref)  # I6
        return ref

    def _unchanged_document(
        self, tenant_id: TenantId, session: OnboardingSession
    ) -> ObjectRef | None:
        """El anverso aceptado, si el objeto sigue siendo el que se leyó (I6); si no, `None`."""
        document = session.document_image
        if document is None:
            return None
        try:
            self._c.storage.get(tenant_id, document)
        except (IntegrityError, ObjectNotFoundError):
            _logger.warning("la imagen del documento cambió después de leerse")
            return None
        return document

    def _register_selfie(
        self, session: OnboardingSession, ref: ObjectRef, command: SubmitSelfieCommand
    ) -> None:
        artifact = build_selfie_artifact(ref, purgeable_after_seconds=command.purge_after_seconds)
        updated = session.register_artifact(artifact)
        self._c.sessions.save(updated, expected_version=session.version)

    def _register_reference(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        command: SubmitSelfieCommand,
    ) -> None:
        """Registra la foto de referencia o, si no se puede, la borra del almacén.

        Un dato biométrico sin artefacto no tiene fecha de purga (invariante I7).
        """
        previous = session.artifact(ArtifactSlot.LIVENESS_REFERENCE)
        try:
            artifact = build_liveness_reference_artifact(
                ref, purgeable_after_seconds=command.purge_after_seconds
            )
            updated = session.register_artifact(artifact)
            self._c.sessions.save(updated, expected_version=session.version)
        except Exception:
            self._discard_photo(tenant_id, ref)
            raise
        if previous is not None and previous.ref.key != ref.key:
            self._discard_photo(tenant_id, previous.ref)

    def _discard_photo(self, tenant_id: TenantId, ref: ObjectRef) -> None:
        """Borra una foto sin registro. Un fallo se avisa, pero no tapa el error original."""
        try:
            deleted = self._c.storage.delete_many(tenant_id, (ref,))
        except Exception:
            deleted = 0
        if deleted == 0:
            _logger.warning("no se pudo borrar una foto de referencia sin registro")

    def _run_liveness(
        self,
        session: OnboardingSession,
        result: LivenessResult,
        command: SubmitSelfieCommand,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
    ) -> OnboardingSession:
        step_id = _find_step(session, Capability.BIOMETRICS_LIVENESS)
        if step_id is None:
            return session

        provider = ProviderRef(result.provider_id, result.pad_level)
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.LIVENESS,
            provider=provider,
            verdict=Verdict.PASS if result.passed else Verdict.FAIL,
            scores={
                "liveness_score": result.score,
                "injection_detected": 1.0 if result.injection_detected else 0.0,
                # 1.0: el proveedor evaluó la inyección; 0.0: no la evaluó (no es «sin inyección»).
                "injection_reported": 1.0 if result.injection_reported else 0.0,
            },
            thresholds={"liveness_min": result.threshold},
        )
        state = StepState.SUCCEEDED if result.passed else StepState.NEGATIVE
        session, advanced = _advance(session, step_id, provider, state, evidence)
        if advanced:
            steps[step_id] = str(state)
            evidences.append(evidence)
            audit.append(
                EventType.STEP_COMPLETED,
                actor=command.principal,
                attributes={"step_id": step_id, **result.audit_summary()},
            )
        return session

    def _record_uncompared(
        self,
        session: OnboardingSession,
        liveness: LivenessResult,
        reason: str,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitSelfieCommand,
    ) -> OnboardingSession:
        """Deja constancia de que la comparación no se hizo, con resultado negativo."""
        step_id = _find_step(session, Capability.BIOMETRICS_FACEMATCH)
        if step_id is None:
            return session
        provider = ProviderRef(liveness.provider_id, f"no-{reason.split('_')[0]}-image")
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.FACE_MATCH,
            provider=provider,
            verdict=Verdict.FAIL,
            scores={"similarity": 0.0, reason: 1.0},
            thresholds={"face_match_min": self._c.settings.face_match_min_similarity},
        )
        session, advanced = _advance(session, step_id, provider, StepState.NEGATIVE, evidence)
        if advanced:
            steps[step_id] = str(StepState.NEGATIVE)
            evidences.append(evidence)
            audit.append(
                EventType.STEP_COMPLETED,
                actor=command.principal,
                attributes={"step_id": step_id, reason: True, "matched": False},
            )
        return session

    def _run_face_match(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        reference: ObjectRef,
        candidate: ObjectRef,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitSelfieCommand,
    ) -> tuple[float, bool, bool, bool, OnboardingSession] | None:
        """Compara los rostros; `None` si el paso existe pero no puede correr todavía.

        Devuelve similitud, coincidencia aprobada, banda gris, rechazo del cotejo y sesión. Una
        coincidencia que queda por confirmar no es coincidencia aprobada ni rechazo.
        """
        step_id = _find_step(session, Capability.BIOMETRICS_FACEMATCH)
        if step_id is not None and not session.can_run(step_id):
            return None
        threshold = self._c.settings.face_match_min_similarity
        grey_low = self._c.settings.face_match_grey_band_low
        result = self._c.face_match.compare(tenant_id, reference, candidate, threshold=threshold)
        # Coincidencia parcial (no todos los rostros del documento): la resuelve una persona.
        partial = result.partial_match
        rejected = partial or not result.matched
        grey_band = partial or grey_low <= result.similarity < threshold
        # ADR-0021: el rostro debe estar en la zona del documento. La regla se aplica aquí,
        # igual para todas las nubes.
        faces = result.target_faces
        face_check = check_faces(
            session.document_text_area,
            None if faces is None else [face.box for face in faces],
        )
        portrait_review = False
        if partial or faces == ():
            verdict, portrait_review = Verdict.INCONCLUSIVE, True
        elif not result.matched:
            verdict = Verdict.INCONCLUSIVE if grey_band else Verdict.FAIL
        elif (
            face_check is not DocumentFaceCheck.INSIDE
            or not self._c.settings.document_face_auto_match
        ):
            verdict, portrait_review = Verdict.INCONCLUSIVE, True
        else:
            verdict = Verdict.PASS
        matched = verdict is Verdict.PASS
        if step_id is None:
            return result.similarity, matched, grey_band, rejected, session

        provider = ProviderRef(result.provider_id, result.model_version)
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.FACE_MATCH,
            provider=provider,
            verdict=verdict,
            scores={
                "similarity": result.similarity,
                "quality_candidate": result.quality_candidate,
                "quality_reference": result.quality_reference,
                # Qué se comparó: la evidencia solo admite puntuaciones numéricas.
                "candidate_is_document_front": 1.0,
                "partial_match": 1.0 if partial else 0.0,
                # 1.0: la ubicación del retrato no se confirmó y decide una persona.
                "portrait_review": 1.0 if portrait_review else 0.0,
                # Resultado del control, sin coordenadas: elige la razón que ve el revisor.
                "document_face_check": FACE_CHECK_CODES[face_check],
            },
            thresholds={"face_match_min": threshold, "grey_band_low": grey_low},
        )
        state = {
            Verdict.PASS: StepState.SUCCEEDED,
            Verdict.INCONCLUSIVE: StepState.INCONCLUSIVE,
            Verdict.FAIL: StepState.NEGATIVE,
        }[verdict]
        session, advanced = _advance(session, step_id, provider, state, evidence)
        if advanced:
            steps[step_id] = str(state)
            evidences.append(evidence)
            audit.append(
                EventType.STEP_COMPLETED,
                actor=command.principal,
                attributes={
                    "step_id": step_id,
                    "grey_band": grey_band,
                    "reference_slot": str(ArtifactSlot.LIVENESS_REFERENCE),
                    "candidate_slot": str(ArtifactSlot.DOC_FRONT),
                    **result.audit_summary(),
                    "matched": matched,
                    "partial_match": partial,
                    "document_face_check": str(face_check),
                },
            )
        return result.similarity, matched, grey_band, rejected, session


#: Intentos para liberar una prueba de vida si otro caso de uso guarda a la vez.
_RELEASE_ATTEMPTS = 3


@dataclass(slots=True)
class _Attempt:
    """Prueba de vida en evaluación.

    `rejected` indica que ya hubo un rechazo real; `saved`, que el resultado final ya se guardó
    (con su auditoría, en un solo acto).
    """

    provider_session_id: str
    rejected: bool = False
    saved: bool = False


def _provider_id(session: OnboardingSession) -> str:
    binding = session.attributes.get("liveness")
    if isinstance(binding, Mapping):
        return str(binding.get("provider_id", "unknown"))
    return "unknown"


def _find_step(session: OnboardingSession, capability: Capability) -> str | None:
    for step in session.steps:
        if step.capability is capability and not step.is_terminal:
            return step.step_id
    return None


def _advance(
    session: OnboardingSession,
    step_id: str,
    provider: ProviderRef,
    state: StepState,
    evidence: Evidence | None,
) -> tuple[OnboardingSession, bool]:
    """Avanza el paso si sus dependencias cerraron; `False` indica que no se tocó nada."""
    if not session.can_run(step_id):
        return session, False
    advanced = session.start_step(step_id, provider).complete_step(
        step_id, state=state, evidence=evidence
    )
    return advanced, True


def _skip_step(session: OnboardingSession, capability: Capability) -> OnboardingSession:
    """Cierra como omitido el paso abierto de esa capacidad, si sus dependencias lo permiten."""
    step_id = _find_step(session, capability)
    if step_id is None or not session.can_run(step_id):
        return session
    return session.complete_step(step_id, state=StepState.SKIPPED)


def _scoped_key(tenant_id: TenantId, key: str) -> str:
    prefix = f"tenants/{tenant_id.value}/"
    cleaned = key.lstrip("/")
    return cleaned if cleaned.startswith(prefix) else prefix + cleaned


__all__ = ["ArtifactSlot", "SubmitSelfie", "SubmitSelfieCommand", "SubmitSelfieResult"]
