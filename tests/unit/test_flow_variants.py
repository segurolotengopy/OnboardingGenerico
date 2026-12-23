"""Ninguna sesión queda sin salida, en todos los flujos que el validador acepta.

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
from typing import Any

from onboarding_generico.application import (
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
from onboarding_generico.domain.enums import SessionState, StepState
from onboarding_generico.domain.value_objects import SessionId, TenantId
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
PREFIXES: tuple[tuple[str, ...], ...] = (
    (),
    ("blurry",),
    ("ocr_down",),
    ("blurry", "selfie"),
    ("selfie", "blurry"),
    ("back", "selfie"),
    ("good", "blurry"),
    ("decide", "selfie"),
)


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


class _Client:
    """Las acciones de un cliente contra una sesión."""

    def __init__(self, container: Container, tenant: TenantId) -> None:
        self.c = container
        self.tenant = tenant
        self.counter = 0
        self.session_id = (
            StartSession(container)
            .execute(
                StartSessionCommand(
                    tenant_id=tenant.value,
                    subject_ref="subj-1",
                    country="MX",
                    document_type="INE_2019",
                    principal=PRINCIPAL,
                )
            )
            .session_id
        )

    def session(self) -> Any:
        return self.c.sessions.get(self.tenant, SessionId(self.session_id))

    def _upload(self, name: str, data: bytes) -> tuple[Any, str, str]:
        key = f"sessions/{self.session_id}/{name}"
        ref = self.c.storage.put(self.tenant, key, data, content_type="image/jpeg")
        return ref, key, hashlib.sha256(data).hexdigest()

    def document(self, slot: str, *, blurry: bool = False) -> None:
        self.counter += 1
        ref, key, digest = self._upload(f"{slot}-{self.counter}", f"img{self.counter}".encode())
        self.c.ocr.script(ref, MRZ)
        self.c.mrz.script(ref, MRZ)
        self.c.llm.script("MX/INE_2019", dict(CLAIMS))
        if blurry:
            self.c.alignment.script(
                ref,
                AlignmentResult(
                    aligned=ref, detected=True, sharpness=0.1, glare=0.9, resolution_px=200
                ),
            )
        SubmitDocument(self.c).execute(
            SubmitDocumentCommand(
                tenant_id=self.tenant.value,
                session_id=self.session_id,
                slot=slot,
                object_key=key,
                sha256=digest,
                principal=PRINCIPAL,
            )
        )

    def selfie(self) -> None:
        started = StartLiveness(self.c).execute(
            StartLivenessCommand(
                tenant_id=self.tenant.value, session_id=self.session_id, principal=PRINCIPAL
            )
        )
        photo, _, _ = self._upload(f"foto-{started.provider_session_id}", b"vivo")
        _, key, digest = self._upload("SELFIE", b"selfie")
        self.c.liveness.script(started.provider_session_id, score=0.97, audited_image=photo)
        SubmitSelfie(self.c).execute(
            SubmitSelfieCommand(
                tenant_id=self.tenant.value,
                session_id=self.session_id,
                object_key=key,
                sha256=digest,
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

    def act(self, action: str) -> None:
        with contextlib.suppress(DomainError, ProviderError, ValidationError):
            if action == "good":
                self.document("DOC_FRONT")
            elif action == "blurry":
                self.document("DOC_FRONT", blurry=True)
            elif action == "back":
                self.document("DOC_BACK")
            elif action == "selfie":
                self.selfie()
            elif action == "decide":
                self.decide()
            else:
                real = self.c.ocr

                class _Down:
                    def detect_text(self, *args: Any, **kwargs: Any) -> Any:
                        raise ProviderError("OCR caído")

                    def __getattr__(self, name: str) -> Any:
                        return getattr(real, name)

                object.__setattr__(self.c, "ocr", _Down())
                try:
                    self.document("DOC_FRONT")
                finally:
                    object.__setattr__(self.c, "ocr", real)


def test_no_accepted_flow_leaves_a_session_without_a_way_out(
    settings: Settings, tenant: TenantId, flow_spec_document: dict[str, Any]
) -> None:
    accepted = 0
    failures: list[str] = []
    for name, document in _variants(flow_spec_document):
        spec = FlowSpec.parse(document)
        if not FlowSpecValidator().validate(spec).ok:
            continue
        accepted += 1
        container = build_inmemory_container(settings)
        provision_demo_tenant(container, tenant, principal=PRINCIPAL)
        container.spec_registry.publish(spec)
        for prefix in PREFIXES:
            client = _Client(container, tenant)
            for action in prefix:
                client.act(action)
            # El camino normal: anverso bueno, prueba de vida y selfie, decisión.
            client.act("good")
            client.act("selfie")
            try:
                result = client.decide()
            except DomainError as exc:
                if client.session().state not in {
                    SessionState.RETAINED,
                    SessionState.PENDING_REVIEW,
                }:
                    failures.append(f"{name} {prefix}: {exc.message}")
                    continue
                result = None
            session = client.session()
            face = session.step(FACE).state
            if face is not StepState.SUCCEEDED and result is not None:
                failures.append(f"{name} {prefix}: cotejo {face}, sesión {session.state}")
    assert failures == []
    assert accepted == ACCEPTED_VARIANTS


#: Variantes de la plantilla que el validador acepta.
ACCEPTED_VARIANTS = 432
