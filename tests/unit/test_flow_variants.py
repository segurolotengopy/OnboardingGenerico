"""Ninguna sesión queda sin salida, en todos los flujos que el validador acepta.

El cliente solo usa claves que le entregó el sistema (las de la creación de la sesión y las de
`RequestUploadTarget`) sobre el almacén de una sola escritura, e incluye proveedores que fallan
siempre con una imagen.

Se generan las variantes de la plantilla: con y sin alineación, OCR, extracción, MRZ y
validación cruzada, y con la prueba de vida y el cotejo colgando de cada paso presente. Tras
cualquier prefijo de acciones del cliente, seguir el camino normal debe llegar a la decisión.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import itertools
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from onboarding_generico.application import (
    RequestUploadCommand,
    RequestUploadTarget,
    ResolveDecision,
    ResolveDecisionCommand,
    StartLiveness,
    StartLivenessCommand,
    StartSession,
    StartSessionCommand,
    SubmitDocument,
    SubmitDocumentCommand,
    SubmitSelfie,
    SubmitSelfieCommand,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.validator import FlowSpecValidator
from onboarding_generico.config import Settings
from onboarding_generico.container import (
    Container,
    build_inmemory_container,
    provision_demo_tenant,
)
from onboarding_generico.domain.enums import (
    ArtifactSlot,
    Capability,
    SessionState,
    StepState,
)
from onboarding_generico.domain.session import MAX_UPLOAD_REQUESTS
from onboarding_generico.domain.value_objects import ObjectRef, SessionId, TenantId
from onboarding_generico.errors import DomainError, ProviderError, ValidationError
from onboarding_generico.ports.imaging import AlignmentResult

PRINCIPAL = "svc-requester"
MRZ = (
    "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
)
CLAIMS = {
    "first_name": "ANNA MARIA",
    "last_name": "ERIKSSON",
    "id_number": "D23145890",
    "birth_date": "1974-08-12",
}

ALIGN, OCR, EXTRACT, MRZ_STEP, CROSS = (
    "document_alignment",
    "data_extraction_ocr",
    "semantic_extraction",
    "mrz_parse",
    "cross_field_validation",
)
LIVENESS, FACE = "liveness_check", "biometric_matching"
DOCUMENT_STEPS = (ALIGN, OCR, EXTRACT, MRZ_STEP, CROSS)
#: Dependencias de la plantilla; si falta una, se hereda la del paso que falta.
TEMPLATE_DEPENDENCIES = {
    ALIGN: (),
    OCR: (ALIGN,),
    EXTRACT: (OCR,),
    MRZ_STEP: (OCR,),
    CROSS: (EXTRACT, MRZ_STEP),
}
#: Contenido con el que el OCR falla siempre.
POISON = b"imagen-que-el-proveedor-no-puede-leer"
PREFIXES: tuple[tuple[str, ...], ...] = (
    (),
    ("blurry",),
    ("ocr_down",),
    ("poison",),
    ("blurry", "selfie"),
    ("selfie", "blurry"),
    ("back", "selfie"),
    ("good", "blurry"),
    ("good", "poison_back"),
    ("good", "blurry_back", "selfie"),
    ("good", "liveness_down"),
    ("decide", "selfie"),
    ("exhaust_front",),
    ("exhaust_back", "good"),
    ("exhaust_selfie",),
)


@pytest.fixture()
def settings(settings: Settings) -> Settings:
    """Con la aprobación automática encendida: se esperan cotejos que aprueban."""
    return replace(settings, document_face_auto_match=True)


def _inherited(step: str, present: set[str]) -> list[str]:
    found: list[str] = []
    for dependency in TEMPLATE_DEPENDENCIES[step]:
        found += [dependency] if dependency in present else _inherited(dependency, present)
    return list(dict.fromkeys(found))


def _variants(template: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    steps = {s["id"]: s for s in template["steps"]}
    for flags in itertools.product((False, True), repeat=len(DOCUMENT_STEPS)):
        present = [s for s, on in zip(DOCUMENT_STEPS, flags, strict=True) if on]
        for liveness_on, face_on in itertools.product((None, *present), repeat=2):
            document = copy.deepcopy(template)
            chosen = []
            for step_id in (*present, LIVENESS, FACE):
                step = copy.deepcopy(steps[step_id])
                step["inputs"] = {}
                if step_id == LIVENESS:
                    step["depends_on"] = [liveness_on] if liveness_on else []
                elif step_id == FACE:
                    step["depends_on"] = [LIVENESS, *([face_on] if face_on else [])]
                else:
                    step["depends_on"] = _inherited(step_id, set(present))
                chosen.append(step)
            document["steps"] = chosen
            document["decision_policy"]["rules"] = []
            yield f"{'+'.join(present)}|vida<-{liveness_on}|cotejo<-{face_on}", document


def _two_face_variants(template: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Plantilla de `docs/04`: un OCR por cara y la MRZ leída del dorso."""
    steps = {s["id"]: s for s in template["steps"]}
    ocr_back = "data_extraction_ocr_back"
    for align, extract_both, mrz_on, cross_on, liveness_on in itertools.product(
        (False, True), (False, True), (False, True), (False, True), (False, True)
    ):
        document = copy.deepcopy(template)
        first = [ALIGN] if align else []

        def step(source: str, depends: list[str], **extra: Any) -> dict[str, Any]:
            made = copy.deepcopy(steps[source])
            made.update({"depends_on": depends, "inputs": {}}, **extra)
            return made

        chosen = [step(ALIGN, [])] if align else []
        chosen.append(step(OCR, first))
        chosen.append(step(OCR, first, id=ocr_back, inputs={"page": "BACK"}))
        chosen.append(step(EXTRACT, [OCR, ocr_back] if extract_both else [OCR]))
        if mrz_on:
            chosen.append(step(MRZ_STEP, [ocr_back]))
        if cross_on:
            chosen.append(step(CROSS, [EXTRACT, *([MRZ_STEP] if mrz_on else [])]))
        chosen.append(step(LIVENESS, first if liveness_on else []))
        chosen.append(step(FACE, [LIVENESS, EXTRACT]))
        document["steps"] = chosen
        document["decision_policy"]["rules"] = []
        flags = f"{align}{extract_both}{mrz_on}{cross_on}{liveness_on}"
        yield f"dos caras {flags}", document


def _slot_variants(template: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Formas de flujo representativas, con cada combinación de ranuras quitada."""
    full = dict(_variants(template))
    complete = f"{'+'.join(DOCUMENT_STEPS)}|vida<-{ALIGN}|cotejo<-{CROSS}"
    documents_only = copy.deepcopy(full[complete])
    documents_only["steps"] = [
        s for s in documents_only["steps"] if s["id"] not in {LIVENESS, FACE}
    ]
    liveness_only = copy.deepcopy(full[complete])
    liveness_only["steps"] = [s for s in liveness_only["steps"] if s["id"] == LIVENESS]
    liveness_only["steps"][0]["depends_on"] = []
    shapes = {
        "completo": full[complete],
        "solo documento": documents_only,
        "solo vida": liveness_only,
        "dos caras": dict(_two_face_variants(template))["dos caras TrueTrueTrueTrueTrue"],
    }
    slots = [a["slot"] for a in template["required_artifacts"]]
    for name, shape in shapes.items():
        for size in range(1, len(slots) + 1):
            for removed in itertools.combinations(slots, size):
                document = copy.deepcopy(shape)
                document["required_artifacts"] = [
                    a for a in document["required_artifacts"] if a["slot"] not in removed
                ]
                yield f"{name} sin {'+'.join(removed)}", document


class _Client:
    """Las acciones de un cliente, que solo usa las claves que le entregó el sistema."""

    def __init__(self, container: Container, tenant: TenantId) -> None:
        self.c = container
        self.tenant = tenant
        self.counter = 0
        started = StartSession(container).execute(
            StartSessionCommand(
                tenant_id=tenant.value,
                subject_ref="subj-1",
                country="MX",
                document_type="INE_2019",
                principal=PRINCIPAL,
            )
        )
        self.session_id = started.session_id
        #: Destinos sin usar por ranura.
        self.targets: dict[str, str] = {t.slot: t.url for t in started.upload_targets}
        self.exhausted: set[str] = set()

    def session(self) -> Any:
        return self.c.sessions.get(self.tenant, SessionId(self.session_id))

    def _new_url(self, slot: str) -> str:
        return (
            RequestUploadTarget(self.c)
            .execute(
                RequestUploadCommand(
                    tenant_id=self.tenant.value,
                    session_id=self.session_id,
                    slot=slot,
                    principal=PRINCIPAL,
                )
            )
            .target.url
        )

    def _upload(self, slot: str, data: bytes) -> tuple[ObjectRef, str]:
        url = self.targets.pop(slot, None) or self._new_url(slot)
        key = self.c.storage.resolve_presigned(url)
        self.c.storage.upload_presigned(url, data)
        ref = ObjectRef.build(
            scheme="mem",
            bucket=self.c.settings.artifact_bucket,
            key=key,
            sha256=hashlib.sha256(data).hexdigest(),
            content_type="image/jpeg",
        )
        return ref, key

    def document(self, slot: str, *, blurry: bool = False, data: bytes = b"") -> None:
        self.counter += 1
        ref, key = self._upload(slot, data or f"img{self.counter}".encode())
        # Las líneas impresas de las que sale la zona del documento (ADR-0021). Sin la MRZ:
        # repetiría los nombres y, sin fecha de caducidad en los datos, no quedarían tres campos.
        self.c.ocr.script(ref, "\n".join(CLAIMS.values()))
        self.c.mrz.script(ref, MRZ)
        self.c.llm.script("MX/INE_2019", dict(CLAIMS))
        if blurry:
            self.c.alignment.script(
                ref,
                AlignmentResult(
                    aligned=ref, detected=True, sharpness=0.1, glare=0.9, resolution_px=200
                ),
            )
        result = SubmitDocument(self.c).execute(
            SubmitDocumentCommand(
                tenant_id=self.tenant.value,
                session_id=self.session_id,
                slot=slot,
                object_key=key,
                sha256=ref.sha256,
                principal=PRINCIPAL,
            )
        )
        if result.upload_target is not None:
            self.targets[slot] = result.upload_target.url

    def selfie(self) -> None:
        started = StartLiveness(self.c).execute(
            StartLivenessCommand(
                tenant_id=self.tenant.value, session_id=self.session_id, principal=PRINCIPAL
            )
        )
        photo = self.c.storage.put(
            self.tenant,
            f"sessions/{self.session_id}/foto-{started.provider_session_id}",
            b"vivo",
            content_type="image/jpeg",
        )
        self.counter += 1
        ref, key = self._upload("SELFIE", f"selfie{self.counter}".encode())
        self.c.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
        SubmitSelfie(self.c).execute(
            SubmitSelfieCommand(
                tenant_id=self.tenant.value,
                session_id=self.session_id,
                object_key=key,
                sha256=ref.sha256,
                liveness_session_id=started.provider_session_id,
                principal=PRINCIPAL,
            )
        )

    def decide(self) -> Any:
        return ResolveDecision(self.c).execute(
            ResolveDecisionCommand(
                tenant_id=self.tenant.value, session_id=self.session_id, principal=PRINCIPAL
            )
        )

    def _failing(self, port: str, method: str, when: Any, action: Any) -> None:
        """Ejecuta `action` con un proveedor cuyo `method` falla cuando `when` lo indica."""
        real = getattr(self.c, port)
        client = self

        class _Down:
            def __getattr__(self, name: str) -> Any:
                original = getattr(real, name)
                if name != method:
                    return original

                def call(*args: Any, **kwargs: Any) -> Any:
                    if when(client, args):
                        raise ProviderError("proveedor caído")
                    return original(*args, **kwargs)

                return call

        object.__setattr__(self.c, port, _Down())
        try:
            action()
        finally:
            object.__setattr__(self.c, port, real)

    def act(self, action: str) -> None:
        def poisoned(client: _Client, args: tuple[Any, ...]) -> bool:
            return bool(client.c.storage.get(client.tenant, args[1]) == POISON)

        with contextlib.suppress(DomainError, ProviderError, ValidationError):
            if action == "good":
                self.document("DOC_FRONT")
            elif action == "blurry":
                self.document("DOC_FRONT", blurry=True)
            elif action == "back":
                self.document("DOC_BACK")
            elif action == "blurry_back":
                self.document("DOC_BACK", blurry=True)
            elif action == "selfie":
                self.selfie()
            elif action == "decide":
                self.decide()
            elif action == "ocr_down":
                self._failing(
                    "ocr", "detect_text", lambda *_: True, lambda: self.document("DOC_FRONT")
                )
            elif action.startswith("poison"):
                slot = "DOC_BACK" if action == "poison_back" else "DOC_FRONT"
                self._failing(
                    "ocr", "detect_text", poisoned, lambda: self.document(slot, data=POISON)
                )
            elif action == "liveness_down":
                self._failing("liveness", "get_result", lambda *_: True, self.selfie)
            else:
                slot = action.removeprefix("exhaust_")
                slot = "SELFIE" if slot == "selfie" else f"DOC_{slot.upper()}"
                self.targets.pop(slot, None)
                try:
                    for _ in range(MAX_UPLOAD_REQUESTS + 1):
                        self._new_url(slot)
                except DomainError:
                    if self.session().uploads_exhausted(ArtifactSlot(slot)):
                        self.exhausted.add(slot)
                    raise


def _check(
    settings: Settings,
    tenant: TenantId,
    name: str,
    spec: FlowSpec,
    failures: list[str],
) -> None:
    container = build_inmemory_container(settings)
    provision_demo_tenant(container, tenant, principal=PRINCIPAL)
    container.spec_registry.publish(spec)
    for prefix in PREFIXES:
        client = _Client(container, tenant)
        for action in prefix:
            client.act(action)
        # El camino normal: anverso bueno, dorso si el flujo lo lee, selfie y decisión, con
        # las ranuras que el flujo declara.
        session = client.session()
        if session.upload_slot(ArtifactSlot.DOC_FRONT) is not None:
            client.act("good")
        if session.back_steps:
            client.act("back")
        if session.has_step(LIVENESS):
            client.act("selfie")
        try:
            result = client.decide()
        except DomainError as exc:
            if client.session().state not in {SessionState.RETAINED, SessionState.PENDING_REVIEW}:
                failures.append(f"{name} {prefix}: {exc.message}")
                continue
            result = None
        session = client.session()
        if not session.has_step(FACE):
            continue
        face = session.step(FACE).state
        # Una ranura agotada puede dejar el cotejo sin hacer, pero nunca aprobado.
        closed = client.exhausted & {"DOC_FRONT", "SELFIE"}
        if closed or "DOC_BACK" in client.exhausted:
            unreviewed = result is not None and session.state is not SessionState.PENDING_REVIEW
            if unreviewed and face is not StepState.SUCCEEDED:
                failures.append(f"{name} {prefix}: aprobado sin cotejo")
        elif face is not StepState.SUCCEEDED and result is not None:
            # Sin extracción al aceptar el anverso no hay zona del documento (ADR-0021): la
            # salida es la revisión humana, nunca la aprobación.
            reads_front = any(
                s.capability is Capability.EXTRACTION_SEMANTIC
                and not session.waits_for_back(s.step_id)
                for s in session.steps
            )
            unlocated = (
                not reads_front
                and session.document_text_area is None
                and face is StepState.INCONCLUSIVE
                and session.state is SessionState.PENDING_REVIEW
            )
            if not unlocated:
                failures.append(f"{name} {prefix}: cotejo {face}, sesión {session.state}")


def test_no_accepted_flow_leaves_a_session_without_a_way_out(
    settings: Settings, tenant: TenantId, flow_spec_document: dict[str, Any]
) -> None:
    accepted = two_face = reduced = 0
    failures: list[str] = []
    for name, document in _variants(flow_spec_document):
        spec = FlowSpec.parse(document)
        if FlowSpecValidator().validate(spec).ok:
            accepted += 1
            _check(settings, tenant, name, spec, failures)
    for name, document in _two_face_variants(flow_spec_document):
        spec = FlowSpec.parse(document)
        report = FlowSpecValidator().validate(spec)
        ids = set(spec.step_ids)
        if MRZ_STEP in ids and CROSS not in ids:
            assert not report.ok, name
            continue
        assert report.ok, report
        two_face += 1
        _check(settings, tenant, name, spec, failures)
    for name, document in _slot_variants(flow_spec_document):
        spec = FlowSpec.parse(document)
        if FlowSpecValidator().validate(spec).ok:
            reduced += 1
            _check(settings, tenant, name, spec, failures)
    assert failures == []
    assert reduced == REDUCED_VARIANTS
    assert accepted == ACCEPTED_VARIANTS
    assert two_face == 24


#: Variantes de la plantilla que el validador acepta.
ACCEPTED_VARIANTS = 328
#: Variantes con ranuras quitadas que el validador acepta.
REDUCED_VARIANTS = 6
