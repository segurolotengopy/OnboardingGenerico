"""`SubmitDocument`: ranuras admitidas y orden entre guardado y auditoría."""

from __future__ import annotations

from typing import Any

import pytest

from onboarding_generico.application import (
    StartSession,
    StartSessionCommand,
    SubmitDocument,
    SubmitDocumentCommand,
)
from onboarding_generico.application.submit_document import _coerce_slot
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import ArtifactSlot
from onboarding_generico.domain.events import verify_chain
from onboarding_generico.domain.value_objects import SessionId, TenantId
from onboarding_generico.errors import ConcurrencyError, ValidationError

PRINCIPAL = "svc-requester"
MRZ = (
    "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
)


def _start(container: Container) -> str:
    result = StartSession(container).execute(
        StartSessionCommand(
            tenant_id="acme",
            subject_ref="subj-1",
            country="MX",
            document_type="INE_2019",
            principal=PRINCIPAL,
        )
    )
    return str(result.session_id)


def _command(session_id: str, slot: str, key: str, digest: str, size: int) -> SubmitDocumentCommand:
    return SubmitDocumentCommand(
        tenant_id="acme",
        session_id=session_id,
        slot=slot,
        object_key=key,
        sha256=digest,
        size_bytes=size,
        principal=PRINCIPAL,
    )


@pytest.mark.parametrize("slot", ["SELFIE", "LIVENESS_VIDEO", "PROOF_OF_ADDRESS"])
def test_non_document_slots_are_rejected_with_400(
    container: Container, tenant: TenantId, upload: Any, slot: str
) -> None:
    """El objeto existe y es íntegro: el rechazo es por la ranura, no por el objeto."""
    session_id = _start(container)
    key = f"sessions/{session_id}/{slot}"
    _, digest, size = upload(container, tenant, key, b"imagen")
    with pytest.raises(ValidationError) as caught:
        SubmitDocument(container).execute(_command(session_id, slot, key, digest, size))
    assert caught.value.http_status == 400
    assert caught.value.details["field"] == "slot"
    session = container.sessions.get(tenant, SessionId(session_id))
    assert session.artifacts == ()


def test_server_only_slot_is_still_rejected() -> None:
    with pytest.raises(ValidationError) as caught:
        _coerce_slot("LIVENESS_REFERENCE")
    assert caught.value.details["field"] == "slot"


@pytest.mark.parametrize("slot", ["DOC_FRONT", "DOC_BACK", " doc_back "])
def test_front_and_back_are_accepted(slot: str) -> None:
    assert _coerce_slot(slot) in {ArtifactSlot.DOC_FRONT, ArtifactSlot.DOC_BACK}


def test_failed_persist_leaves_no_step_events(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    """Si el guardado final falla, la auditoría no registra pasos que no se guardaron."""
    session_id = _start(container)
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"imagen-frontal")
    container.ocr.script(ref, MRZ)
    container.mrz.script(ref, MRZ)
    container.llm.script(
        "MX/INE_2019",
        {
            "first_name": "ANNA MARIA",
            "last_name": "ERIKSSON",
            "id_number": "D23145890",
            "birth_date": "1974-08-12",
        },
    )
    real_save = container.sessions.save
    calls: list[int] = []

    def flaky_save(session: Any, *, expected_version: int | None = None) -> Any:
        calls.append(1)
        if len(calls) == 2:  # 1.º: registro del artefacto; 2.º: guardado final
            raise ConcurrencyError("escritor concurrente")
        return real_save(session, expected_version=expected_version)

    container.sessions.save = flaky_save  # type: ignore[method-assign]
    with pytest.raises(ConcurrencyError):
        SubmitDocument(container).execute(_command(session_id, "DOC_FRONT", key, digest, size))

    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    kinds = [str(event.event_type) for event in trail]
    assert "STEP_COMPLETED" not in kinds
    assert kinds.count("ARTIFACT_REGISTERED") == 1
    verify_chain(trail)


def test_successful_submit_audits_steps_after_saving(
    container: Container, tenant: TenantId, upload: Any
) -> None:
    session_id = _start(container)
    key = f"sessions/{session_id}/DOC_FRONT"
    ref, digest, size = upload(container, tenant, key, b"imagen-frontal")
    container.ocr.script(ref, MRZ)
    container.mrz.script(ref, MRZ)
    container.llm.script(
        "MX/INE_2019",
        {
            "first_name": "ANNA MARIA",
            "last_name": "ERIKSSON",
            "id_number": "D23145890",
            "birth_date": "1974-08-12",
        },
    )
    SubmitDocument(container).execute(_command(session_id, "DOC_FRONT", key, digest, size))
    trail = container.sessions.audit_trail(tenant, SessionId(session_id))
    kinds = [str(event.event_type) for event in trail]
    assert kinds[0] == "SESSION_CREATED"
    assert kinds[1] == "ARTIFACT_REGISTERED"
    assert kinds.count("STEP_COMPLETED") >= 3
    verify_chain(trail)
