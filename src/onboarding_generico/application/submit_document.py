"""Caso de uso: registrar y procesar una imagen de documento.

Ejecuta la cadena alineación → OCR → MRZ → validación cruzada y sella una
evidencia por paso. Puntos que conviene explicitar:

- El artefacto se registra por **referencia**, con su sha256 verificado antes
  de que ningún paso lo consuma (invariante I6).
- La MRZ es opcional: no todos los documentos LATAM presentan una legible. Si
  falta, el paso se marca `SKIPPED`, no `FAILED`. `SKIPPED` no implica aprobación: si el flujo
  declara la MRZ y no hay lectura, la decisión lo manda a revisión humana, salvo que el
  inquilino apague `require_mrz`.
- La validación cruzada MRZ ↔ OCR produce una evidencia con el **número** de
  discrepancias por campo, nunca los valores: el expediente de auditoría no
  puede llevar PII en claro.
- Los datos de identidad extraídos se persisten **cifrados** con el
  `tenant_id` como AAD.
- La imagen del anverso que leyeron y validaron los pasos queda ligada a la sesión (es la
  candidata del cotejo facial) y desde entonces no se admite otro anverso. El dorso nunca es
  candidata: se le mide la calidad y, solo si el flujo declara pasos que lo leen (OCR o MRZ),
  se ejecutan con él, después de aceptado el anverso.
- Supuesto de seguridad: **el almacén no permite sobrescribir una clave de subida**. Por eso
  cada captura usa una clave nueva (`RequestUploadTarget`; si se pide recaptura, la respuesta
  ya trae el destino mientras queden direcciones) y repetir una clave con otro contenido
  responde 409. La reverificación del `sha256` antes de ligar y antes de comparar es solo una
  defensa adicional.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, ClassVar

from ..domain.document_region import BoundingBox, locate_text_area
from ..domain.enums import (
    SERVER_ONLY_SLOTS,
    ArtifactSlot,
    Capability,
    DataClass,
    EventType,
    EvidenceKind,
    StepState,
    Verdict,
)
from ..domain.identity import IdentityClaimSet
from ..domain.mrz import MrzCrossCheckResult, MrzRecord, cross_check
from ..domain.session import MAX_UPLOAD_REQUESTS, OnboardingSession
from ..domain.value_objects import (
    Artifact,
    Evidence,
    ObjectRef,
    ProviderRef,
    SessionId,
    TenantId,
    utc_now,
)
from ..errors import (
    ConcurrencyError,
    DomainError,
    MrzParseError,
    ObjectNotFoundError,
    ProviderError,
    ValidationError,
)
from ..observability import correlation_scope, get_logger
from ..ports.ocr import OcrResult
from .pending_audit import PendingAudit
from .request_upload import issue_upload
from .start_session import UploadTarget
from .tenant_state import assert_tenant_operational

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container
    from ..ports.imaging import AlignmentResult
    from ..ports.llm import ExtractionResult

_logger = get_logger("application.submit_document")

#: Esquema de extracción estructurada. El adaptador del LLM valida contra él y
#: lanza `ProviderContractViolationError` si la respuesta no encaja.
IDENTITY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "first_name": {"type": "string"},
        "last_name": {"type": "string"},
        "id_number": {"type": "string"},
        "birth_date": {"type": "string", "format": "date"},
        "expiry_date": {"type": "string", "format": "date"},
        "issuing_state": {"type": "string"},
        "nationality": {"type": "string"},
        "sex": {"type": "string", "enum": ["M", "F", "X"]},
        "document_type": {"type": "string"},
    },
    "required": ["first_name", "last_name", "id_number", "birth_date"],
}


@dataclass(frozen=True, slots=True)
class SubmitDocumentCommand:
    """Petición de procesamiento de una cara del documento."""

    tenant_id: str
    session_id: str
    slot: str
    object_key: str
    sha256: str
    content_type: str = "image/jpeg"
    size_bytes: int = 0
    principal: str = "svc-requester"
    correlation_id: str | None = None
    expected_mrz_format: str | None = None


@dataclass(frozen=True, slots=True)
class SubmitDocumentResult:
    """Resultado del procesamiento, sin PII."""

    session_id: str
    state: str
    slot: str
    steps: Mapping[str, str]
    mrz_valid: bool | None
    mrz_failed_checks: tuple[str, ...]
    discrepancies: tuple[str, ...]
    minor_discrepancies: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    recapture_required: bool
    #: Destino de carga de la siguiente captura y su clave; solo si se pide recaptura.
    upload_target: UploadTarget | None = None
    upload_object_key: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "state": self.state,
            "slot": self.slot,
            "steps": dict(self.steps),
            "mrz": {
                "valid": self.mrz_valid,
                "failed_checks": list(self.mrz_failed_checks),
            },
            "cross_check": {
                "discrepancies": list(self.discrepancies),
                "minor_discrepancies": list(self.minor_discrepancies),
            },
            "evidence_ids": list(self.evidence_ids),
            "recapture_required": self.recapture_required,
        }
        if self.upload_target is not None:
            target = self.upload_target
            payload["upload_target"] = {
                "slot": target.slot,
                "object_key": self.upload_object_key,
                "url": target.url,
                "max_bytes": target.max_bytes,
                "mime_types": list(target.mime_types),
                "expires_in_seconds": target.expires_in_seconds,
                "required_headers": dict(target.required_headers),
            }
        return payload


class SubmitDocument:
    """Registra el artefacto y ejecuta los pasos documentales."""

    __slots__ = ("_c",)

    #: Umbrales por defecto de calidad de captura. Es una constante de clase
    #: compartida por todas las instancias, así que se expone como vista de
    #: solo lectura: una escritura accidental afectaría a todos los tenants.
    DEFAULT_QUALITY: ClassVar[Mapping[str, float]] = MappingProxyType(
        {"min_sharpness": 0.55, "max_glare": 0.30, "min_resolution_px": 1000}
    )

    def __init__(self, container: Container) -> None:
        self._c = container

    def execute(self, command: SubmitDocumentCommand) -> SubmitDocumentResult:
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
            slot = _coerce_slot(command.slot)
            if slot is ArtifactSlot.DOC_FRONT and session.document_image is not None:
                raise DomainError("el documento ya fue aceptado: no se admite otro anverso")
            if session.uploads_exhausted(slot):
                raise DomainError("se agotaron las capturas de esa ranura")
            if slot is ArtifactSlot.DOC_BACK and session.is_upload_closed(slot):
                raise DomainError("el dorso ya fue leído: no se admite otro")
            reads_back = slot is ArtifactSlot.DOC_BACK and any(
                not session.step(i).is_terminal for i in session.back_steps
            )
            if reads_back:
                if session.document_image is None:
                    raise DomainError("primero se envía el anverso del documento")
                # I6: el anverso se vuelve a leer, así que debe seguir siendo el aceptado.
                self._c.storage.get(tenant_id, session.document_image)
            self._assert_issued_key(tenant_id, session, slot, command)
            self._assert_new_key(tenant_id, session, slot, command)
            ref = self._register_artifact(tenant_id, session, slot, command)
            session = self._c.sessions.get(tenant_id, session_id)
            stored_version = session.version

            audit = PendingAudit(self._c.sessions, tenant_id, session_id)
            # El artefacto ya está guardado (`_register_artifact`): este evento es cierto.
            audit.append(
                EventType.ARTIFACT_REGISTERED,
                actor=command.principal,
                attributes={"slot": str(slot), "size_bytes": command.size_bytes},
            )
            audit.flush()

            steps: dict[str, str] = {}
            evidences: list[Evidence] = []
            back = slot is ArtifactSlot.DOC_BACK
            if back:
                aligned = self._c.alignment.align(tenant_id, ref, page="BACK")
                poor = not self._meets_quality(aligned)
                if poor or not reads_back:
                    result = self._result(session, slot, steps, None, (), (), (), poor)
                    return self._with_next_upload(result, tenant_id) if poor else result
                aligned_ref = aligned.aligned
            before = session

            if not back:
                aligned_ref, session, recapture = self._run_alignment(
                    tenant_id, session, ref, steps, evidences, audit, command
                )
                if recapture:
                    self._persist(session, stored_version, audit)
                    result = self._result(session, slot, steps, None, (), (), (), True)
                    return self._with_next_upload(result, tenant_id)

            ocr_result, session = self._run_ocr(
                tenant_id, session, aligned_ref, steps, evidences, audit, command, back=back
            )
            text = ocr_result.text
            claims, session = self._run_extraction(
                tenant_id, session, aligned_ref, text, steps, evidences, audit, command, back=back
            )
            claims = self._claims_for_back(tenant_id, session, claims, back)
            mrz_result, session = self._run_mrz(
                tenant_id, session, aligned_ref, claims, steps, evidences, audit, command, back=back
            )
            mrz_result = mrz_result or self._earlier_mrz(
                tenant_id, session, aligned_ref, claims, back
            )
            session = self._run_cross_field(
                session, mrz_result, claims, steps, evidences, audit, command
            )

            if not back:
                # La geometría es de la imagen leída: solo vale para la que se liga.
                area = None
                if aligned_ref == ref:
                    area = locate_text_area(
                        [(block.text, block.box) for block in ocr_result.blocks],
                        {k: v for k, v in claims.as_dict().items() if isinstance(v, str)},
                    )
                session = self._bind_if_read(before, session, ref, area)
            if session.document_image is not None:
                # Defensa adicional (I6): se liga solo si el objeto sigue siendo el leído.
                try:
                    self._c.storage.get(tenant_id, ref)
                except ObjectNotFoundError as exc:
                    # Solo una purga borra un objeto ya registrado: la sesión cambió.
                    raise ConcurrencyError(
                        "la sesión cambió mientras se leía el documento"
                    ) from exc
            self._persist(session, stored_version, audit)
            return self._result(
                session,
                slot,
                steps,
                mrz_result.mrz_valid if mrz_result else None,
                mrz_result.failed_check_digits if mrz_result else (),
                mrz_result.discrepancies if mrz_result else (),
                mrz_result.minor_discrepancies if mrz_result else (),
                False,
                evidences,
            )

    # -- Pasos -------------------------------------------------------------

    def _register_artifact(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        slot: ArtifactSlot,
        command: SubmitDocumentCommand,
    ) -> ObjectRef:
        ref = ObjectRef.build(
            scheme=self._scheme(),
            bucket=self._c.settings.artifact_bucket,
            key=self._scoped_key(tenant_id, command.object_key),
            sha256=command.sha256,
            size_bytes=command.size_bytes,
            content_type=command.content_type,
        )
        if not self._c.storage.exists(tenant_id, ref):
            raise ValidationError(
                "el objeto no está en el almacén: cárguelo con la URL "
                "prefirmada antes de registrarlo",
                field="object_key",
            )
        # I6: se verifica el sha256 antes de que ningún paso consuma el objeto.
        self._c.storage.get(tenant_id, ref)
        artifact = Artifact(
            slot=slot, ref=ref, data_class=DataClass.DOCUMENT, captured_at=utc_now()
        )
        updated = session.register_artifact(artifact)
        self._c.sessions.save(updated, expected_version=session.version)
        return ref

    def _run_alignment(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitDocumentCommand,
    ) -> tuple[ObjectRef, OnboardingSession, bool]:
        step_id = self._find_step(session, Capability.DOCUMENT_ALIGNMENT)
        result = self._c.alignment.align(tenant_id, ref, page="FRONT")
        meets = self._meets_quality(result)
        if step_id is None:
            return result.aligned, session, not meets

        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.DOCUMENT_ALIGNMENT,
            provider=ProviderRef(result.provider_id),
            verdict=Verdict.PASS if meets else Verdict.FAIL,
            scores={
                "sharpness": result.sharpness,
                "glare": result.glare,
                "resolution_px": float(result.resolution_px),
            },
            thresholds={k: float(v) for k, v in self.DEFAULT_QUALITY.items()},
        )
        state = StepState.SUCCEEDED if meets else StepState.NEGATIVE
        session = self._advance(session, step_id, ProviderRef(result.provider_id), state, evidence)
        steps[step_id] = str(state)
        evidences.append(evidence)
        self._audit_step(audit, command, step_id, evidence)
        return result.aligned, session, not meets

    def _run_ocr(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitDocumentCommand,
        *,
        back: bool,
    ) -> tuple[OcrResult, OnboardingSession]:
        step_id = self._find_step(session, Capability.OCR_DOCUMENT, back=back)
        if back and step_id is None:
            return OcrResult(), session
        chain_of_providers = self._c.capabilities.resolve_provider(
            tenant_id,
            Capability.OCR_DOCUMENT,
            country=session.country,
            document_type=str(session.document_type),
        )
        provider = chain_of_providers[0] if chain_of_providers else ProviderRef("unknown")

        try:
            ocr_result = self._c.ocr.detect_text(tenant_id, ref, page="BACK" if back else "FRONT")
        except ProviderError as exc:
            # La cadena de reserva se activa arriba, en el dispatcher; aquí se
            # deja constancia del fallo con su código estable.
            if step_id is not None:
                session = self._advance(
                    session, step_id, provider, StepState.FAILED, None, error_code=exc.code
                )
                steps[step_id] = str(StepState.FAILED)
            raise

        min_confidence = ocr_result.min_confidence
        threshold = self._c.settings.ocr_min_field_confidence

        if step_id is not None:
            evidence = Evidence.create(
                step_id=step_id,
                kind=EvidenceKind.OCR,
                provider=provider,
                verdict=Verdict.PASS if min_confidence >= threshold else Verdict.INCONCLUSIVE,
                scores={
                    "min_field_confidence": min_confidence,
                    "block_count": float(len(ocr_result.blocks)),
                },
                thresholds={"min_field_confidence": threshold},
            )
            state = StepState.SUCCEEDED if min_confidence >= threshold else StepState.INCONCLUSIVE
            session = self._advance(session, step_id, provider, state, evidence)
            steps[step_id] = str(state)
            evidences.append(evidence)
            self._audit_step(audit, command, step_id, evidence)

        # El texto del OCR es PII: se guarda cifrado y no se registra. El del dorso no se
        # guarda: reemplazaría los datos ya extraídos del anverso.
        if not back:
            raw = {"raw_text": ocr_result.text}
            self._store_claims(audit, tenant_id, session.session_id, raw)
        return ocr_result, session

    def _run_extraction(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        text: str,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitDocumentCommand,
        *,
        back: bool,
    ) -> tuple[IdentityClaimSet, OnboardingSession]:
        """Extracción estructurada con LLM multimodal.

        Es el patrón portable: los procesadores de identidad de ambas nubes
        cubren esencialmente EE. UU., así que la semántica por país la aporta
        el LLM, que sí tiene paridad total entre AWS y GCP.
        """
        step_id = self._find_step(session, Capability.EXTRACTION_SEMANTIC)
        if step_id is None:
            return IdentityClaimSet.create(source="ocr"), session

        provider = ProviderRef("claude_primary", "1.0.0")
        front = session.document_image if back else None
        if front is not None:
            # Los datos que identifican salen del anverso aceptado; del dorso, nada.
            result = self._extract_front(tenant_id, session, front)
        else:
            result = self._extract(tenant_id, session, text, (ref,))
        claims = IdentityClaimSet.from_mapping(dict(result.data), source="llm")
        threshold = self._c.settings.ocr_min_field_confidence
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.SEMANTIC_EXTRACTION,
            provider=provider,
            verdict=(
                Verdict.PASS if result.min_field_confidence >= threshold else Verdict.INCONCLUSIVE
            ),
            scores={"min_field_confidence": result.min_field_confidence},
            thresholds={"min_field_confidence": threshold},
        )
        state = (
            StepState.SUCCEEDED
            if result.min_field_confidence >= threshold
            else StepState.INCONCLUSIVE
        )
        session = self._advance(session, step_id, provider, state, evidence)
        steps[step_id] = str(state)
        evidences.append(evidence)
        self._audit_step(audit, command, step_id, evidence, extra=result.audit_summary())
        self._store_claims(audit, tenant_id, session.session_id, claims.as_dict())
        return claims, session

    def _extract(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        text: str,
        images: tuple[ObjectRef, ...],
    ) -> ExtractionResult:
        return self._c.llm.extract_structured(
            tenant_id,
            prompt=f"Extraiga los campos de identidad del documento.\n{text}",
            schema=IDENTITY_SCHEMA,
            image_refs=images,
            template=f"{session.country}/{session.document_type}",
        )

    def _extract_front(
        self, tenant_id: TenantId, session: OnboardingSession, front: ObjectRef
    ) -> ExtractionResult:
        """Extracción con la imagen y el texto del anverso aceptado."""
        text = self._c.ocr.detect_text(tenant_id, front, page="FRONT").text
        return self._extract(tenant_id, session, text, (front,))

    def _claims_for_back(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        claims: IdentityClaimSet,
        back: bool,
    ) -> IdentityClaimSet:
        """Datos del anverso, ya extraídos en su envío, para contrastar la MRZ del dorso."""
        front = session.document_image
        extracted = any(
            s.capability is Capability.EXTRACTION_SEMANTIC and s.state is StepState.SUCCEEDED
            for s in session.steps
        )
        pending_cross = self._find_step(session, Capability.MRZ_PARSE, back=True) is not None
        # `source` es `llm` solo si la extracción corrió en este mismo envío.
        if not (
            back and front is not None and extracted and pending_cross and claims.source != "llm"
        ):
            return claims
        result = self._extract_front(tenant_id, session, front)
        return IdentityClaimSet.from_mapping(dict(result.data), source="llm")

    def _earlier_mrz(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        claims: IdentityClaimSet,
        back: bool,
    ) -> MrzCrossCheckResult | None:
        """Relee la MRZ del anverso si la validación cruzada quedó esperando al dorso."""
        read = any(
            s.capability is Capability.MRZ_PARSE
            and s.step_id not in session.back_steps
            and s.state in {StepState.SUCCEEDED, StepState.NEGATIVE}
            for s in session.steps
        )
        front = session.document_image
        extracted = any(
            s.capability is Capability.EXTRACTION_SEMANTIC and s.state is StepState.SUCCEEDED
            for s in session.steps
        )
        if not (back and read and front is not None):
            return None
        if self._find_step(session, Capability.VALIDATION_CROSSFIELD) is None:
            return None
        if extracted and claims.source != "llm":
            result = self._extract_front(tenant_id, session, front)
            claims = IdentityClaimSet.from_mapping(dict(result.data), source="llm")
        try:
            record = self._c.mrz.read(tenant_id, front)
        except MrzParseError:
            return None
        return _cross_check_mrz(record, claims)[0]

    def _run_mrz(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        ref: ObjectRef,
        claims: IdentityClaimSet,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitDocumentCommand,
        *,
        back: bool,
    ) -> tuple[MrzCrossCheckResult | None, OnboardingSession]:
        step_id = self._find_step(session, Capability.MRZ_PARSE, back=back)
        if step_id is None:
            return None, session
        provider = ProviderRef("local_mrz", "1.0.0")
        try:
            record = self._c.mrz.read(tenant_id, ref)
        except MrzParseError:
            # No todos los documentos LATAM llevan MRZ legible: es SKIPPED,
            # no FAILED. Marcarlo como fallo dispararía reintentos inútiles. La falta de la
            # evidencia la valora la decisión (`require_mrz`).
            session = self._advance(session, step_id, provider, StepState.SKIPPED, None)
            steps[step_id] = str(StepState.SKIPPED)
            return None, session

        result, dates_readable = _cross_check_mrz(record, claims)
        valid = dates_readable and record.is_valid
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.MRZ,
            provider=provider,
            verdict=Verdict.PASS if valid else Verdict.FAIL,
            scores={
                "checks_passed": float(sum(1 for ok in record.check_results.values() if ok)),
                "checks_failed": float(len(record.failed_checks)),
            },
        )
        state = StepState.SUCCEEDED if valid else StepState.NEGATIVE
        session = self._advance(session, step_id, provider, state, evidence)
        steps[step_id] = str(state)
        evidences.append(evidence)
        summary = record.audit_summary()
        if not dates_readable:
            summary = {**summary, "is_valid": False, "reason": "unreadable_date"}
        self._audit_step(audit, command, step_id, evidence, extra=summary)

        # Lo leído del dorso solo se contrasta: nunca se guarda como identidad.
        if not back and dates_readable:
            self._store_claims(audit, tenant_id, session.session_id, record.to_claims().as_dict())
        return result, session

    def _run_cross_field(
        self,
        session: OnboardingSession,
        mrz_result: MrzCrossCheckResult | None,
        claims: IdentityClaimSet,
        steps: dict[str, str],
        evidences: list[Evidence],
        audit: PendingAudit,
        command: SubmitDocumentCommand,
    ) -> OnboardingSession:
        step_id = self._find_step(session, Capability.VALIDATION_CROSSFIELD)
        waiting = any(
            s.capability is Capability.MRZ_PARSE
            and s.step_id in session.back_steps
            and session.is_reachable(s.step_id)
            for s in session.steps
        )
        if step_id is None or (mrz_result is None and waiting):
            return session
        provider = ProviderRef("internal_crossfield", "1.0.0")
        if mrz_result is None:
            # Sin MRZ no hay con qué contrastar: el paso no aplica y se cierra como omitido,
            # igual que `mrz_parse`. Abierto, nadie lo ejecutaría y la sesión no podría decidirse.
            # Omitido no es aprobado: la decisión valora la evidencia que falta.
            session = self._advance(session, step_id, provider, StepState.SKIPPED, None)
            if session.step(step_id).is_terminal:
                steps[step_id] = str(StepState.SKIPPED)
            return session
        # Sin el número en las dos fuentes no hay coherencia que afirmar, coincida o no el
        # resto: revisión humana, que ningún umbral relaja. Una MRZ inválida ya va a revisión.
        uncompared = mrz_result.mrz_valid and not mrz_result.compared
        verdict = Verdict.PASS if mrz_result.is_consistent else Verdict.FAIL
        state = StepState.SUCCEEDED if mrz_result.is_consistent else StepState.NEGATIVE
        if uncompared:
            # La evidencia inconclusa lleva a revisión; el paso se cierra como omitido para
            # no impedir el cotejo facial que dependa de él.
            verdict, state = Verdict.INCONCLUSIVE, StepState.SKIPPED
        scores = {
            "discrepancies": float(len(mrz_result.discrepancies)),
            "minor_discrepancies": float(len(mrz_result.minor_discrepancies)),
        }
        if "id_number" in mrz_result.discrepancies:
            # Aparte del recuento: la decisión no lo somete a ninguna tolerancia.
            scores["document_number_mismatch"] = 1.0
        evidence = Evidence.create(
            step_id=step_id,
            kind=EvidenceKind.CROSS_FIELD,
            provider=provider,
            verdict=verdict,
            scores=scores,
            thresholds={"max_discrepancies": 0.0},
        )
        session = self._advance(session, step_id, provider, state, evidence)
        steps[step_id] = str(state)
        evidences.append(evidence)
        self._audit_step(audit, command, step_id, evidence, extra=mrz_result.as_dict())
        return session

    # -- Auxiliares --------------------------------------------------------

    def _assert_issued_key(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        slot: ArtifactSlot,
        command: SubmitDocumentCommand,
    ) -> None:
        """Solo claves de esta sesión entregadas para la ranura: la purga borra por sesión."""
        prefix = f"tenants/{tenant_id.value}/"
        key = self._scoped_key(tenant_id, command.object_key).removeprefix(prefix)
        if not session.is_issued_upload(slot, key):
            raise ValidationError(
                "la clave no es una que el sistema haya entregado para esa ranura",
                field="object_key",
            )

    def _assert_new_key(
        self,
        tenant_id: TenantId,
        session: OnboardingSession,
        slot: ArtifactSlot,
        command: SubmitDocumentCommand,
    ) -> None:
        """Una captura distinta no reutiliza la clave de la anterior.

        Reenviar el mismo objeto (mismo `sha256`) sí se admite: es el reintento tras un fallo
        del proveedor, que no exige volver a cargar nada.
        """
        previous = session.artifact(slot)
        if (
            previous is not None
            and previous.ref.key == self._scoped_key(tenant_id, command.object_key)
            and previous.ref.sha256 != command.sha256
        ):
            raise DomainError("cada captura nueva se carga con una clave nueva")

    def _with_next_upload(
        self, result: SubmitDocumentResult, tenant_id: TenantId
    ) -> SubmitDocumentResult:
        """Añade el destino de la recaptura, con el mismo tope que `RequestUploadTarget`.

        Si ya no quedan direcciones, la respuesta va sin destino: pedirlo de forma explícita
        responde 409 y cierra la ranura.
        """
        slot = ArtifactSlot(result.slot)
        session = self._c.sessions.get(tenant_id, SessionId(result.session_id))
        if (
            session.upload_slot(slot) is None
            or session.is_upload_closed(slot)
            or session.upload_requests(slot) >= MAX_UPLOAD_REQUESTS
        ):
            return result
        issued = issue_upload(self._c, tenant_id, session, slot)
        return replace(result, upload_target=issued.target, upload_object_key=issued.object_key)

    def _meets_quality(self, result: AlignmentResult) -> bool:
        return result.meets(
            min_sharpness=float(self.DEFAULT_QUALITY["min_sharpness"]),
            max_glare=float(self.DEFAULT_QUALITY["max_glare"]),
            min_resolution_px=int(self.DEFAULT_QUALITY["min_resolution_px"]),
        )

    @staticmethod
    def _bind_if_read(
        before: OnboardingSession,
        after: OnboardingSession,
        ref: ObjectRef,
        text_area: BoundingBox | None,
    ) -> OnboardingSession:
        """Liga `ref` si con este envío el anverso queda aceptado.

        Se llama solo con una imagen que superó la calidad. En un flujo con OCR o extracción
        queda aceptada cuando en este envío se cerró esa lectura (si ya estaba cerrada, la
        cerró otra imagen). En un flujo sin ellos, la primera que supere la calidad.
        """
        # Las lecturas que esperan al dorso no cuentan: el anverso se acepta en su envío.
        readers = [
            s
            for s in before.steps
            if s.capability in {Capability.OCR_DOCUMENT, Capability.EXTRACTION_SEMANTIC}
            and not before.waits_for_back(s.step_id)
        ]
        read_now = any(not s.is_terminal and after.step(s.step_id).is_terminal for s in readers)
        if after.document_image is None and (read_now or not readers):
            return after.bind_document_image(ref, text_area)
        return after

    def _advance(
        self,
        session: OnboardingSession,
        step_id: str,
        provider: ProviderRef,
        state: StepState,
        evidence: Evidence | None,
        *,
        error_code: str | None = None,
    ) -> OnboardingSession:
        if not session.can_run(step_id):
            return session
        running = session.start_step(step_id, provider)
        return running.complete_step(step_id, state=state, evidence=evidence, error_code=error_code)

    def _persist(
        self, session: OnboardingSession, stored_version: int, audit: PendingAudit
    ) -> None:
        """Persiste el agregado tras la cadena de pasos junto con su auditoría.

        Los eventos de los pasos se acumulan en `audit` y se escriben junto con la
        sesión en un solo acto (`commit`): si falla el guardado (por ejemplo
        `ConcurrencyError`) no queda auditoría de evidencias que nunca se guardaron, y si
        falla la escritura de la auditoría la sesión tampoco queda guardada.

        `stored_version` es la versión guardada al registrar el artefacto: el
        agregado avanzó varias versiones en memoria, pero si otro escritor
        (por ejemplo `SubmitSelfie`, que consume la prueba de vida) guardó
        mientras corrían OCR y extracción, esta copia es vieja y guardarla sin
        control revertiría su cambio (`consumed` volvería a `False`).
        """
        audit.commit(session, expected_version=stored_version)

    def _audit_step(
        self,
        audit: PendingAudit,
        command: SubmitDocumentCommand,
        step_id: str,
        evidence: Evidence,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        attributes: dict[str, Any] = {
            "step_id": step_id,
            "evidence_id": evidence.evidence_id,
            "verdict": str(evidence.verdict),
            "provider": str(evidence.provider),
        }
        if extra:
            attributes.update(dict(extra))
        audit.append(EventType.STEP_COMPLETED, actor=command.principal, attributes=attributes)

    def _store_claims(
        self,
        audit: PendingAudit,
        tenant_id: TenantId,
        session_id: SessionId,
        data: Mapping[str, Any],
    ) -> None:
        """Cifra los atributos de identidad con el AAD del tenant.

        Se escriben en `_persist`, en el mismo acto que la sesión: si una purga se
        confirmó antes, el guardado falla por versión y no queda dato alguno.
        """
        encrypted = self._c.cipher.encrypt_item(tenant_id, dict(data), record_id=session_id.value)
        audit.stage_session_data({"encrypted": encrypted})

    @staticmethod
    def _find_step(
        session: OnboardingSession, capability: Capability, *, back: bool | None = None
    ) -> str | None:
        """Paso de esa capacidad que puede correr ahora; `back` filtra la cara que lee."""
        for step in session.steps:
            if (
                step.capability is capability
                and session.can_run(step.step_id)
                and (back is None or (step.step_id in session.back_steps) is back)
            ):
                return step.step_id
        return None

    def _scheme(self) -> str:
        return {"aws": "s3", "gcp": "gs"}.get(self._c.settings.cloud_provider, "mem")

    @staticmethod
    def _scoped_key(tenant_id: TenantId, key: str) -> str:
        prefix = f"tenants/{tenant_id.value}/"
        cleaned = key.lstrip("/")
        return cleaned if cleaned.startswith(prefix) else prefix + cleaned

    @staticmethod
    def _result(
        session: OnboardingSession,
        slot: ArtifactSlot,
        steps: Mapping[str, str],
        mrz_valid: bool | None,
        failed_checks: tuple[str, ...],
        discrepancies: tuple[str, ...],
        minor: tuple[str, ...],
        recapture: bool,
        evidences: list[Evidence] | None = None,
    ) -> SubmitDocumentResult:
        return SubmitDocumentResult(
            session_id=session.session_id.value,
            state=str(session.state),
            slot=str(slot),
            steps=dict(steps),
            mrz_valid=mrz_valid,
            mrz_failed_checks=failed_checks,
            discrepancies=discrepancies,
            minor_discrepancies=minor,
            evidence_ids=tuple(e.evidence_id for e in (evidences or ())),
            recapture_required=recapture,
        )


#: Ranuras que `SubmitDocument` procesa: solo las dos caras del documento.
_DOCUMENT_SLOTS: frozenset[ArtifactSlot] = frozenset(
    {ArtifactSlot.DOC_FRONT, ArtifactSlot.DOC_BACK}
)


def _cross_check_mrz(
    record: MrzRecord, claims: IdentityClaimSet
) -> tuple[MrzCrossCheckResult, bool]:
    """Contrasta la MRZ; `False` si sus fechas no se pueden leer.

    Las fechas se convierten recién al contrastar. Una ilegible cuenta como MRZ inválida, no
    como ausente: omitirla dejaría el documento sin ese control. Aquí solo puede fallar lo
    leído de la imagen; los atributos ya vienen construidos.
    """
    try:
        return cross_check(record, claims), True
    except ValidationError:
        unreadable = MrzCrossCheckResult(
            mrz_valid=False,
            failed_check_digits=record.failed_checks,
            discrepancies=(),
            minor_discrepancies=(),
            compared=False,
        )
        return unreadable, False


def _coerce_slot(value: str) -> ArtifactSlot:
    try:
        slot = ArtifactSlot(value.strip().upper())
    except ValueError as exc:
        known = ", ".join(sorted(s.value for s in ArtifactSlot))
        raise ValidationError(
            f"ranura de artefacto desconocida '{value}'; admitidas: {known}", field="slot"
        ) from exc
    if slot in SERVER_ONLY_SLOTS:
        # La foto de referencia la escribe solo el servidor tras verificar al proveedor.
        raise ValidationError("la ranura no admite cargas del cliente", field="slot")
    if slot not in _DOCUMENT_SLOTS:
        raise ValidationError(
            f"este paso solo admite el frente y el dorso del documento, no '{slot}'", field="slot"
        )
    return slot


__all__ = ["SubmitDocument", "SubmitDocumentCommand", "SubmitDocumentResult"]
