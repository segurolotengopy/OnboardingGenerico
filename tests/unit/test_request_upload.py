"""Dirección nueva de subida, lectura del dorso y tope de capturas."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from test_flow_variants import (
    FACE,
    MRZ_STEP,
    PRINCIPAL,
    _Client,
    _two_face_variants,
)

from onboarding_generico.application import (
    RequestUploadCommand,
    RequestUploadTarget,
    SubmitDocument,
    SubmitDocumentCommand,
)
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.validator import FlowSpecValidator
from onboarding_generico.config import Settings
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import (
    ArtifactSlot,
    EvidenceKind,
    SessionState,
    StepState,
    Verdict,
)
from onboarding_generico.domain.session import MAX_UPLOAD_REQUESTS
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import DomainError, ProviderError, ValidationError
from onboarding_generico.handlers.aws import lambda_handlers as aws


@pytest.fixture()
def settings(settings: Settings) -> Settings:
    """Con la aprobación automática encendida: se esperan cotejos que aprueban."""
    return replace(settings, document_face_auto_match=True)


@pytest.fixture
def client(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    container.spec_registry.publish(FlowSpec.parse(flow_spec_document))
    return _Client(container, tenant)


@pytest.fixture
def two_face(container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]) -> _Client:
    """Alineación, un OCR por cara, extracción, MRZ del dorso y validación cruzada."""
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueTrueTrueTrueTrue"]
    document["metadata"]["version"] = "9.0.0"
    container.spec_registry.publish(FlowSpec.parse(document))
    return _Client(container, tenant)


def _request(client: _Client, slot: str) -> Any:
    return RequestUploadTarget(client.c).execute(
        RequestUploadCommand(
            tenant_id=client.tenant.value,
            session_id=client.session_id,
            slot=slot,
            principal=PRINCIPAL,
        )
    )


def test_a_new_target_uses_the_slot_limits_of_the_flow(client: _Client) -> None:
    first = _request(client, "DOC_FRONT")
    second = _request(client, "DOC_FRONT")

    assert first.object_key != second.object_key
    assert first.object_key.startswith(f"sessions/{client.session_id}/DOC_FRONT-")
    policy = client.session().upload_slot(ArtifactSlot.DOC_FRONT)
    assert policy is not None
    assert first.target.max_bytes == policy["max_bytes"]
    assert list(first.target.mime_types) == policy["mime_types"]
    assert first.as_dict()["required_headers"] == dict(first.target.required_headers)


@pytest.mark.parametrize("slot", ["DOC_FRONT", "DOC_BACK"])
def test_a_provider_that_always_fails_has_a_way_out(two_face: _Client, slot: str) -> None:
    if slot == "DOC_BACK":
        two_face.document("DOC_FRONT")
    two_face.act("poison_back" if slot == "DOC_BACK" else "poison")

    two_face.document(slot)
    if slot == "DOC_FRONT":
        two_face.document("DOC_BACK")
    two_face.selfie()

    # En este flujo la extracción espera al dorso: al aceptar el anverso no hay zona del
    # documento y el cotejo lo confirma una persona (ADR-0021).
    assert two_face.session().document_text_area is None
    assert two_face.session().step(FACE).state is StepState.INCONCLUSIVE


def test_the_selfie_gets_a_new_target_after_a_provider_failure(client: _Client) -> None:
    client.document("DOC_FRONT")
    with pytest.raises(ProviderError):
        client._failing("liveness", "get_result", lambda *_: True, client.selfie)

    client.selfie()

    assert client.session().step(FACE).state is StepState.SUCCEEDED


def test_an_accepted_front_admits_no_new_target(client: _Client) -> None:
    client.document("DOC_FRONT")
    with pytest.raises(DomainError, match="aceptada"):
        _request(client, "DOC_FRONT")


def test_an_expired_session_admits_no_new_target(client: _Client) -> None:
    session = client.session()
    past = session.created_at - timedelta(seconds=1)
    client.c.sessions.save(
        replace(session, expires_at=past, version=session.version + 1),
        expected_version=session.version,
    )
    with pytest.raises(DomainError, match="venció"):
        _request(client, "DOC_FRONT")


def test_an_unknown_slot_is_rejected(client: _Client) -> None:
    with pytest.raises(ValidationError):
        _request(client, "LIVENESS_REFERENCE")


def test_the_cap_is_final_and_the_session_goes_to_review(client: _Client) -> None:
    for _ in range(MAX_UPLOAD_REQUESTS):
        _request(client, "DOC_FRONT")
    for _ in range(2):
        with pytest.raises(DomainError, match="agotaron"):
            _request(client, "DOC_FRONT")
    client.targets.clear()
    client.act("selfie")

    result = client.decide()

    assert result.review_case_id is not None
    assert client.session().state is SessionState.PENDING_REVIEW


def test_a_quality_recapture_counts_towards_the_cap(client: _Client) -> None:
    for _ in range(MAX_UPLOAD_REQUESTS + 1):
        client.document("DOC_FRONT", blurry=True)

    assert client.session().upload_requests(ArtifactSlot.DOC_FRONT) == MAX_UPLOAD_REQUESTS
    assert "DOC_FRONT" not in client.targets


def test_the_back_waits_for_the_front_and_is_never_the_candidate(two_face: _Client) -> None:
    with pytest.raises(DomainError, match="anverso"):
        two_face.document("DOC_BACK")
    two_face.document("DOC_FRONT")
    front = two_face.session().document_image
    with pytest.raises(DomainError, match="documento"):
        two_face.selfie()

    two_face.targets.pop("DOC_BACK", None)
    two_face.document("DOC_BACK")

    session = two_face.session()
    assert session.document_image == front
    assert session.step(MRZ_STEP).state is StepState.SUCCEEDED
    assert session.is_upload_closed(ArtifactSlot.DOC_BACK)


def test_the_mrz_is_read_from_the_back(two_face: _Client) -> None:
    read: list[str] = []
    two_face.document("DOC_FRONT")

    def spy(_client: _Client, args: tuple[Any, ...]) -> bool:
        read.append(args[1].key)
        return False

    two_face._failing("mrz", "read", spy, lambda: two_face.document("DOC_BACK"))

    assert len(read) == 1
    assert "/DOC_BACK" in read[0]


def test_the_back_mrz_is_contrasted_with_the_data_of_the_front(
    container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]
) -> None:
    """La extracción solo lee el anverso y la MRZ el dorso: la comparación no queda vacía."""
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueFalseTrueTrueTrue"]
    document["metadata"]["version"] = "9.0.0"
    container.spec_registry.publish(FlowSpec.parse(document))
    client = _Client(container, tenant)
    client.document("DOC_FRONT")

    def other_person(_client: _Client, _args: tuple[Any, ...]) -> bool:
        container.llm.script("MX/INE_2019", {"first_name": "OTRA", "id_number": "Z99999999"})
        return False

    client._failing("llm", "extract_structured", other_person, lambda: client.document("DOC_BACK"))

    cross = [e for e in client.session().evidences if e.kind is EvidenceKind.CROSS_FIELD]
    assert len(cross) == 1
    assert cross[0].verdict is Verdict.FAIL


@pytest.mark.parametrize("variant", ["TrueTrueTrueTrueTrue", "TrueFalseTrueTrueTrue"])
def test_the_front_of_one_person_and_the_back_of_another_is_never_approved(
    container: Container, tenant: TenantId, flow_spec_document: dict[str, Any], variant: str
) -> None:
    """La identidad sale del anverso: la MRZ de otra persona en el dorso lleva a revisión."""
    document = dict(_two_face_variants(flow_spec_document))[f"dos caras {variant}"]
    document["metadata"]["version"] = "9.0.0"
    container.spec_registry.publish(FlowSpec.parse(document))
    client = _Client(container, tenant)
    seen: list[tuple[str, tuple[str, ...]]] = []
    real = container.llm

    class _Recording:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def extract_structured(self, *args: Any, **kwargs: Any) -> Any:
            images = tuple(ref.key.rsplit("/", 1)[-1] for ref in kwargs["image_refs"])
            seen.append((kwargs["prompt"], images))
            # Los datos impresos en el anverso son de otra persona que la MRZ del dorso.
            real.script("MX/INE_2019", {"first_name": "OTRA", "id_number": "Z99999999"})
            return real.extract_structured(*args, **kwargs)

    object.__setattr__(container, "llm", _Recording())
    client.document("DOC_FRONT")
    client.document("DOC_BACK")
    client.selfie()
    result = client.decide()

    assert seen
    assert all(images == ("DOC_FRONT",) for _, images in seen)
    cross = [e for e in client.session().evidences if e.kind is EvidenceKind.CROSS_FIELD]
    assert [e.verdict for e in cross] == [Verdict.FAIL]
    assert result.review_case_id is not None


def test_the_back_text_never_reaches_the_extraction(two_face: _Client) -> None:
    prompts: list[str] = []
    real = two_face.c.ocr
    two_face.document("DOC_FRONT")

    class _Texts:
        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def detect_text(self, tenant_id: Any, ref: Any, **kwargs: Any) -> Any:
            found = real.detect_text(tenant_id, ref, **kwargs)
            line = replace(found.blocks[0], text=f"texto-{kwargs['page']}")
            return replace(found, blocks=(line,))

    llm = two_face.c.llm

    class _Prompts:
        def __getattr__(self, name: str) -> Any:
            return getattr(llm, name)

        def extract_structured(self, *args: Any, **kwargs: Any) -> Any:
            prompts.append(kwargs["prompt"])
            return llm.extract_structured(*args, **kwargs)

    object.__setattr__(two_face.c, "ocr", _Texts())
    object.__setattr__(two_face.c, "llm", _Prompts())
    two_face.document("DOC_BACK")

    assert prompts and all("texto-FRONT" in p and "texto-BACK" not in p for p in prompts)


@pytest.mark.parametrize("key", ["sessions/{other}/DOC_FRONT", "sessions/{sid}/DOC_FRONT-cafe"])
def test_a_key_that_was_not_issued_for_the_slot_is_rejected(client: _Client, key: str) -> None:
    other = _Client(client.c, client.tenant).session_id
    wanted = key.format(other=other, sid=client.session_id)
    ref = client.c.storage.put(client.tenant, wanted, b"ajena", content_type="image/jpeg")
    command = SubmitDocumentCommand(
        tenant_id=client.tenant.value,
        session_id=client.session_id,
        slot="DOC_FRONT",
        object_key=wanted,
        sha256=ref.sha256,
        principal=PRINCIPAL,
    )
    with pytest.raises(ValidationError, match="entregado"):
        SubmitDocument(client.c).execute(command)


def test_liveness_without_the_selfie_slot_is_rejected(flow_spec_document: dict[str, Any]) -> None:
    flow_spec_document["required_artifacts"] = [
        a for a in flow_spec_document["required_artifacts"] if a["slot"] != "SELFIE"
    ]
    report = FlowSpecValidator().validate(FlowSpec.parse(flow_spec_document))

    assert not report.ok


def test_a_cross_check_without_data_is_never_a_pass(
    container: Container, tenant: TenantId, flow_spec_document: dict[str, Any]
) -> None:
    """Sin extracción no hay datos del anverso que contrastar con la MRZ del dorso."""
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueTrueTrueTrueTrue"]
    document["metadata"]["version"] = "9.0.0"
    document["steps"] = [s for s in document["steps"] if s["id"] != "semantic_extraction"]
    for step in document["steps"]:
        step["depends_on"] = [
            "data_extraction_ocr" if d == "semantic_extraction" else d for d in step["depends_on"]
        ]
    container.spec_registry.publish(FlowSpec.parse(document))
    client = _Client(container, tenant)
    client.document("DOC_FRONT")
    client.document("DOC_BACK")
    client.selfie()
    result = client.decide()

    cross = [e for e in client.session().evidences if e.kind is EvidenceKind.CROSS_FIELD]
    assert [e.verdict for e in cross] == [Verdict.INCONCLUSIVE]
    # En este flujo la extracción espera al dorso: al aceptar el anverso no hay zona del
    # documento y el cotejo lo confirma una persona (ADR-0021).
    assert client.session().document_text_area is None
    assert client.session().step(FACE).state is StepState.INCONCLUSIVE
    assert result.review_case_id is not None


def test_a_read_back_admits_no_other_back(two_face: _Client) -> None:
    spare = _request(two_face, "DOC_BACK")
    two_face.document("DOC_FRONT")
    two_face.document("DOC_BACK")
    two_face.targets["DOC_BACK"] = spare.target.url

    with pytest.raises(DomainError, match="ya fue leído"):
        two_face.document("DOC_BACK")


def test_two_readers_of_the_same_face_are_rejected(flow_spec_document: dict[str, Any]) -> None:
    document = dict(_two_face_variants(flow_spec_document))["dos caras TrueTrueTrueTrueTrue"]
    for step in document["steps"]:
        step["inputs"] = {}

    report = FlowSpecValidator().validate(FlowSpec.parse(document))

    assert not report.ok


@pytest.fixture
def _aws(client: _Client) -> Iterator[None]:
    aws.reset_container(client.c)
    yield
    aws.reset_container(None)


def test_the_aws_route_issues_a_target(client: _Client, _aws: None) -> None:
    response = aws.api_sessions(
        {
            "httpMethod": "POST",
            "path": f"/v1/sessions/{client.session_id}/uploads",
            "body": '{"slot": "DOC_FRONT"}',
            "requestContext": {
                "authorizer": {"tenant_id": client.tenant.value, "principal": PRINCIPAL}
            },
        },
        None,
    )

    assert response["statusCode"] == 201
    assert '"object_key"' in response["body"]
    assert aws._action_for("POST", "/v1/sessions/x/uploads") == "session:submit_artifact"


def test_resending_the_same_image_is_still_allowed(client: _Client) -> None:
    ref, key = client._upload("DOC_FRONT", b"la-misma")
    command = SubmitDocumentCommand(
        tenant_id=client.tenant.value,
        session_id=client.session_id,
        slot="DOC_FRONT",
        object_key=key,
        sha256=ref.sha256,
        principal=PRINCIPAL,
    )

    class _Once:
        calls = 0

    def first_time(_client: _Client, _args: tuple[Any, ...]) -> bool:
        _Once.calls += 1
        return _Once.calls == 1

    client.c.ocr.script(ref, "texto")
    client.c.llm.script("MX/INE_2019", {"first_name": "ANNA"})
    with pytest.raises(ProviderError):
        client._failing(
            "ocr", "detect_text", first_time, lambda: SubmitDocument(client.c).execute(command)
        )

    assert SubmitDocument(client.c).execute(command).recapture_required is False
