"""Cola de revisión humana sobre la tabla del núcleo (`og-{env}-core`).

Un caso es un ítem ``TENANT#<tid>`` / ``REVIEW#<case_id>`` con el caso en JSON y un número de
`version`: toda modificación es condicional, así dos revisores no se quedan con el mismo caso
ni una resolución pisa a otra. GSI1 lo ordena por estado, prioridad y antigüedad bajo
``TENANT#<tid>#REVIEWQ#<estado>``, una partición distinta de la de las sesiones.

La resolución queda en el propio ítem del caso; el log inmutable (S3 Object Lock) no lo
escribe este adaptador.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from typing import Any, Final

from ...config import Settings
from ...domain.enums import DecisionOutcome
from ...domain.value_objects import ObjectRef, SessionId, TenantId, utc_now
from ...errors import ConcurrencyError, DomainError, ValidationError
from ...observability import tenant_scope_error
from ...ports.human_review import (
    HumanReviewPort,
    ReviewCase,
    ReviewReason,
    ReviewResolution,
)
from ._client import resource
from .persistence import _error_code, _pk, _sortable

PENDING: Final[str] = "PENDING_REVIEW"
IN_REVIEW: Final[str] = "IN_REVIEW"
RESOLVED: Final[str] = "RESOLVED"

#: Tope de prioridad: la clave de orden guarda el complemento para leer primero las altas.
_MAX_PRIORITY: Final[int] = 999_999_999


def _case_prefix(tenant_id: TenantId, session_id: SessionId) -> str:
    return f"rev-{tenant_id.value}-{session_id.value}-"


class DynamoDbHumanReview(HumanReviewPort):
    """Revisión humana persistida, visible desde cualquier función."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("core")
        )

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
            # La sesión va en el identificador para poder borrar sus casos en la purga.
            case_id=f"{_case_prefix(tenant_id, session_id)}{uuid.uuid4().hex}",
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
        self._write(case, version=1)
        return case

    def next_case(self, tenant_id: TenantId, reviewer: str) -> ReviewCase | None:
        start_key: dict[str, Any] | None = None
        while True:
            response = self._queue(tenant_id, PENDING, start_key, Limit=10)
            for item in response.get("Items", []):
                # El índice es eventualmente consistente: se relee y se reclama con condición.
                found = self._read(tenant_id, str(item["SK"]).split("#", 1)[1])
                if found is None or found[0].state != PENDING:
                    continue
                assigned = replace(found[0], state=IN_REVIEW, assigned_to=reviewer)
                try:
                    self._write(assigned, version=found[1] + 1)
                except ConcurrencyError:
                    continue  # otro revisor lo tomó primero
                return assigned
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return None

    def release_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase:
        case, version = self._require_open(tenant_id, case_id)
        released = replace(case, state=PENDING, assigned_to=None)
        self._write(released, version=version + 1)
        return released

    def resolve(
        self,
        tenant_id: TenantId,
        case_id: str,
        *,
        outcome: DecisionOutcome,
        reviewer: str,
        notes_digest: str = "",
    ) -> ReviewResolution:
        case, version = self._require_open(tenant_id, case_id)
        if case.assigned_to != reviewer:
            raise DomainError("el caso no está asignado a este revisor", case_id=case_id)
        resolution = ReviewResolution(
            case_id=case_id,
            outcome=outcome,
            reviewer=reviewer,
            notes_digest=notes_digest,
            resolved_at=utc_now(),
        )
        self._write(
            replace(case, state=RESOLVED, assigned_to=reviewer),
            version=version + 1,
            resolution=resolution,
            assignee=reviewer,
        )
        return resolution

    def get_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase | None:
        found = self._read(tenant_id, case_id)
        return found[0] if found else None

    def discard_case(self, tenant_id: TenantId, case_id: str) -> None:
        self._table().delete_item(Key={"PK": _pk(tenant_id), "SK": f"REVIEW#{case_id}"})

    def discard_session_cases(self, tenant_id: TenantId, session_id: SessionId) -> int:
        deleted = 0
        start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
                "ExpressionAttributeValues": {
                    ":pk": _pk(tenant_id),
                    ":prefix": f"REVIEW#{_case_prefix(tenant_id, session_id)}",
                },
                "ProjectionExpression": "SK",
                "ConsistentRead": True,
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._table().query(**kwargs)
            for item in response.get("Items", []):
                self._table().delete_item(Key={"PK": _pk(tenant_id), "SK": item["SK"]})
                deleted += 1
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return deleted

    def pending_count(self, tenant_id: TenantId) -> Mapping[str, int]:
        counts: dict[str, int] = {}
        for state in (PENDING, IN_REVIEW, RESOLVED):
            total = 0
            start_key: dict[str, Any] | None = None
            while True:
                response = self._queue(tenant_id, state, start_key, Select="COUNT")
                total += int(response.get("Count", 0))
                start_key = response.get("LastEvaluatedKey")
                if not start_key:
                    break
            if total:
                counts[state] = total
        return counts

    # -- Interno -----------------------------------------------------------

    def _queue(
        self,
        tenant_id: TenantId,
        state: str,
        start_key: dict[str, Any] | None,
        **extra: Any,
    ) -> Mapping[str, Any]:
        if start_key is not None:
            extra["ExclusiveStartKey"] = start_key
        response: Mapping[str, Any] = self._table().query(
            IndexName="GSI1",
            KeyConditionExpression="GSI1PK = :pk",
            ExpressionAttributeValues={":pk": f"TENANT#{tenant_id.value}#REVIEWQ#{state}"},
            ScanIndexForward=True,
            **extra,
        )
        return response

    def _require_open(self, tenant_id: TenantId, case_id: str) -> tuple[ReviewCase, int]:
        found = self._read(tenant_id, case_id)
        if found is None:
            raise DomainError("caso de revisión inexistente", case_id=case_id)
        if found[0].state == RESOLVED:
            raise DomainError("el caso ya fue resuelto", case_id=case_id)
        return found

    def _read(self, tenant_id: TenantId, case_id: str) -> tuple[ReviewCase, int] | None:
        response = self._table().get_item(
            Key={"PK": _pk(tenant_id), "SK": f"REVIEW#{case_id}"}, ConsistentRead=True
        )
        item = response.get("Item")
        if not item:
            return None
        document = json.loads(str(item["case"]))
        if item.get("tenant_id") != tenant_id.value or document["tenant_id"] != tenant_id.value:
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
        return ReviewCase(**document), int(item["version"])

    def _write(
        self,
        case: ReviewCase,
        *,
        version: int,
        resolution: ReviewResolution | None = None,
        assignee: str | None = None,
    ) -> None:
        """Escribe el caso; la versión 1 exige que no exista y las demás, la anterior."""
        created = case.created_at or utc_now()
        item: dict[str, Any] = {
            "PK": f"TENANT#{case.tenant_id}",
            "SK": f"REVIEW#{case.case_id}",
            "tenant_id": case.tenant_id,
            "version": version,
            "GSI1PK": f"TENANT#{case.tenant_id}#REVIEWQ#{case.state}",
            "GSI1SK": f"{_MAX_PRIORITY - case.priority:09d}#{_sortable(created)}#{case.case_id}",
            "case": json.dumps(asdict(case), default=datetime.isoformat),
        }
        if case.assigned_to is not None:
            item["assigned_to"] = case.assigned_to
        if resolution is not None:
            item["resolution"] = json.dumps(asdict(resolution), default=datetime.isoformat)
        condition: dict[str, Any] = {"ConditionExpression": "attribute_not_exists(SK)"}
        if version > 1:
            condition = {
                "ConditionExpression": "#v = :v",
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": {":v": version - 1},
            }
        if assignee is not None:
            # La asignación se comprueba en la propia escritura, no solo en la lectura previa.
            condition["ConditionExpression"] += " AND #a = :a"
            condition["ExpressionAttributeNames"]["#a"] = "assigned_to"
            condition["ExpressionAttributeValues"][":a"] = assignee
        try:
            self._table().put_item(Item=item, **condition)
        except Exception as exc:
            if _error_code(exc) in {
                "ConditionalCheckFailedException",
                "TransactionConflictException",
            }:
                raise ConcurrencyError("otro escritor modificó el caso de revisión") from exc
            raise


__all__ = ["DynamoDbHumanReview"]
