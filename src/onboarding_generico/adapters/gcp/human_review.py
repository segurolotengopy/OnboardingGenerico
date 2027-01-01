"""Cola de revisión humana en Firestore (`tenants/{tenant}/reviews/{case_id}`).

Mismas reglas que `DynamoDbHumanReview`: un documento por caso, con el caso en JSON. Toda
modificación ocurre dentro de una transacción que primero lee, así dos revisores no se quedan
con el mismo caso, una resolución no pisa a otra y un caso borrado por la purga no reaparece.

`state`, `priority` y `created_at` se repiten en la raíz para el índice de la cola, y
`session_id` para borrar los casos de una sesión (Firestore no busca por prefijo de clave).

La resolución queda en el propio documento del caso; el log inmutable (GCS Bucket Lock) no lo
escribe este adaptador.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any, Final, TypeVar

from ...config import Settings
from ...domain.enums import DecisionOutcome
from ...domain.value_objects import ObjectRef, SessionId, TenantId, utc_now
from ...errors import ConcurrencyError, DomainError, TenantIsolationError, ValidationError
from ...observability import tenant_scope_error
from ...ports.human_review import (
    HumanReviewPort,
    ReviewCase,
    ReviewReason,
    ReviewResolution,
)
from ._client import firestore_client, firestore_transactional
from .persistence import _has_class_name, _tenant_root

PENDING: Final[str] = "PENDING_REVIEW"
IN_REVIEW: Final[str] = "IN_REVIEW"
RESOLVED: Final[str] = "RESOLVED"

#: El mismo tope que en AWS, para que ambas nubes rechacen las mismas prioridades.
_MAX_PRIORITY: Final[int] = 999_999_999

#: Candidatos que se leen al tomar un caso, para saltar los que no estén disponibles.
_QUEUE_SCAN: Final[int] = 10

_T = TypeVar("_T")


class FirestoreHumanReview(HumanReviewPort):
    """Revisión humana persistida, visible desde cualquier instancia."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _db(self) -> Any:
        return firestore_client(self._settings.gcp_project, self._settings.firestore_database)

    def _reviews(self, db: Any, tenant_id: TenantId) -> Any:
        return _tenant_root(db, tenant_id).collection("reviews")

    def open_case(
        self,
        tenant_id: TenantId,
        session_id: SessionId,
        *,
        reasons: Sequence[str],
        priority: int = 50,
        sla_seconds: int = 86_400,
        resume_token: str = "",
        artifacts: Sequence[ObjectRef] = (),
        reason_details: Sequence[ReviewReason] = (),
    ) -> ReviewCase:
        if not 0 <= priority <= _MAX_PRIORITY:
            raise ValidationError("prioridad fuera de rango", field="priority")
        now = utc_now()
        case = ReviewCase(
            case_id=f"rev-{tenant_id.value}-{session_id.value}-{uuid.uuid4().hex}",
            tenant_id=tenant_id.value,
            session_id=session_id.value,
            priority=priority,
            state=PENDING,
            reasons=tuple(reasons),
            sla_due_at=now + timedelta(seconds=sla_seconds),
            resume_token=resume_token,
            artifacts=tuple(artifacts),
            created_at=now,
            reason_details=tuple(reason_details),
        )
        try:
            self._reviews(self._db(), tenant_id).document(case.case_id).create(_document(case))
        except Exception as exc:
            if _has_class_name(exc, "AlreadyExists"):
                raise ConcurrencyError("otro escritor modificó el caso de revisión") from exc
            raise
        return case

    def next_case(self, tenant_id: TenantId, reviewer: str) -> ReviewCase | None:
        db = self._db()
        # Orden del índice de Terraform: prioridad descendente y el más antiguo primero.
        query = (
            self._reviews(db, tenant_id)
            .where("state", "==", PENDING)
            .order_by("priority", direction="DESCENDING")
            .order_by("created_at")
            .limit(_QUEUE_SCAN)
        )

        def _run(tx: Any) -> ReviewCase | None:
            # La consulta va dentro de la transacción: si otro revisor toma el caso antes de
            # confirmar, el SDK reejecuta y se lee el siguiente.
            for snapshot in query.stream(transaction=tx):
                case = _decode(tenant_id, snapshot)
                if case.state != PENDING:
                    continue  # la raíz y el cuerpo no coinciden: no está disponible
                assigned = replace(case, state=IN_REVIEW, assigned_to=reviewer)
                tx.set(self._reviews(db, tenant_id).document(case.case_id), _document(assigned))
                return assigned
            return None

        return self._transact(db, _run)

    def release_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase:
        db = self._db()

        def _run(tx: Any) -> ReviewCase:
            reference, case = self._require_open(db, tx, tenant_id, case_id)
            released = replace(case, state=PENDING, assigned_to=None)
            tx.set(reference, _document(released))
            return released

        return self._transact(db, _run)

    def resolve(
        self,
        tenant_id: TenantId,
        case_id: str,
        *,
        outcome: DecisionOutcome,
        reviewer: str,
        notes_digest: str = "",
    ) -> ReviewResolution:
        db = self._db()

        def _run(tx: Any) -> ReviewResolution:
            reference, case = self._require_open(db, tx, tenant_id, case_id)
            if case.assigned_to != reviewer:
                raise DomainError("el caso no está asignado a este revisor", case_id=case_id)
            resolution = ReviewResolution(
                case_id=case_id,
                outcome=outcome,
                reviewer=reviewer,
                notes_digest=notes_digest,
                resolved_at=utc_now(),
            )
            resolved = replace(case, state=RESOLVED, assigned_to=reviewer)
            tx.set(reference, _document(resolved, resolution))
            return resolution

        return self._transact(db, _run)

    def get_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase | None:
        reference = self._reference(self._db(), tenant_id, case_id)
        if reference is None:
            return None
        snapshot = reference.get()
        return _decode(tenant_id, snapshot) if snapshot.exists else None

    def discard_case(self, tenant_id: TenantId, case_id: str) -> None:
        reference = self._reference(self._db(), tenant_id, case_id)
        if reference is not None:
            reference.delete()

    def discard_session_cases(self, tenant_id: TenantId, session_id: SessionId) -> int:
        reviews = self._reviews(self._db(), tenant_id)
        query = reviews.where("session_id", "==", session_id.value).select([])
        deleted = 0
        for snapshot in list(query.stream()):
            reviews.document(snapshot.id).delete()
            deleted += 1
        return deleted

    def pending_count(self, tenant_id: TenantId) -> Mapping[str, int]:
        db = self._db()
        counts: dict[str, int] = {}
        for state in (PENDING, IN_REVIEW, RESOLVED):
            query = self._reviews(db, tenant_id).where("state", "==", state).select([])
            total = sum(1 for _ in query.stream())
            if total:
                counts[state] = total
        return counts

    # -- Interno -----------------------------------------------------------

    def _reference(self, db: Any, tenant_id: TenantId, case_id: str) -> Any:
        """Referencia del caso, o `None` si el identificador no puede ser el de un documento.

        El identificador llega del llamador: una `/` apuntaría a otra ruta y Firestore rechaza
        los demás valores. En todos esos casos el caso simplemente no existe.
        """
        reserved = case_id.startswith("__") and case_id.endswith("__")
        if case_id in ("", ".", "..") or "/" in case_id or reserved:
            return None
        return self._reviews(db, tenant_id).document(case_id)

    def _require_open(
        self, db: Any, tx: Any, tenant_id: TenantId, case_id: str
    ) -> tuple[Any, ReviewCase]:
        reference = self._reference(db, tenant_id, case_id)
        snapshot = None if reference is None else reference.get(transaction=tx)
        if snapshot is None or not snapshot.exists:
            raise DomainError("caso de revisión inexistente", case_id=case_id)
        case = _decode(tenant_id, snapshot)
        if (snapshot.to_dict() or {}).get("state") != case.state:
            raise DomainError("el caso de revisión no está disponible", case_id=case_id)
        if case.state == RESOLVED:
            raise DomainError("el caso ya fue resuelto", case_id=case_id)
        return reference, case

    def _transact(self, db: Any, run: Callable[[Any], _T]) -> _T:
        """Ejecuta `run` en una transacción; `run` no debe tener efectos externos."""
        try:
            result: _T = firestore_transactional(run)(db.transaction())
        except (DomainError, TenantIsolationError):
            raise
        except Exception as exc:
            # Con contención persistente el SDK agota los reintentos.
            if _has_class_name(exc, "Aborted"):
                raise ConcurrencyError("otro escritor modificó el caso de revisión") from exc
            raise
        return result


def _document(case: ReviewCase, resolution: ReviewResolution | None = None) -> dict[str, Any]:
    document: dict[str, Any] = {
        "tenant_id": case.tenant_id,
        "session_id": case.session_id,
        "state": case.state,
        "priority": case.priority,
        "created_at": case.created_at,
        "case": json.dumps(asdict(case), default=datetime.isoformat),
    }
    if resolution is not None:
        document["resolution"] = json.dumps(asdict(resolution), default=datetime.isoformat)
    return document


def _decode(tenant_id: TenantId, snapshot: Any) -> ReviewCase:
    data = snapshot.to_dict() or {}
    document = json.loads(str(data["case"]))
    if data.get("tenant_id") != tenant_id.value or document["tenant_id"] != tenant_id.value:
        raise tenant_scope_error(
            "el caso leído pertenece a otro inquilino", tenant_id=tenant_id.value
        )
    document["reasons"] = tuple(document["reasons"])
    document["reason_details"] = tuple(
        ReviewReason.from_stored(reason) for reason in document.get("reason_details", ())
    )
    document["artifacts"] = tuple(ObjectRef(**ref) for ref in document["artifacts"])
    for name in ("sla_due_at", "created_at"):
        if document[name] is not None:
            document[name] = datetime.fromisoformat(document[name])
    return ReviewCase(**document)


__all__ = ["FirestoreHumanReview"]
