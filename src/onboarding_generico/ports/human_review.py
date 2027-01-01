"""Puerto de revisión humana.

**Ambas nubes abandonaron el human-in-the-loop gestionado**: SageMaker A2I no
admite clientes nuevos, Document AI HITL se apagó el 16 de enero de 2025 y
Vertex AI Data Labeling el 3 de octubre de 2024. La recomendación oficial de
Google es contratar un partner.

Paradójicamente eso **simplifica** el diseño: se construye a medida en ambas
nubes (repositorio + cómputo + interfaz + log WORM) y la asimetría desaparece.
Además A2I nunca dio buena trazabilidad regulatoria: sus plantillas de tarea
estaban pensadas para etiquetado de ML, no para decisiones de cumplimiento.

El log de decisiones va a almacenamiento inmutable (**S3 Object Lock** o
**GCS Bucket Lock**), que es lo que un regulador espera.
"""

from __future__ import annotations

import abc
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from ..domain.enums import Capability, DecisionOutcome, EvidenceKind, ReviewField
from ..domain.value_objects import ObjectRef, SessionId, TenantId
from ..errors import ValidationError

#: Forma de un código de razón estable; se exige completa para que no entre texto libre.
_REASON_CODE: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]{0,63}")


@dataclass(frozen=True, slots=True)
class ReviewReason:
    """A qué se refiere un motivo de revisión. Solo valores cerrados, nunca datos personales."""

    code: str
    kind: EvidenceKind | None = None
    capability: Capability | None = None
    field_name: ReviewField | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not _REASON_CODE.fullmatch(self.code):
            raise ValidationError("código de razón no válido", field="code")
        # Lo leído del almacén llega como texto: se convierte o se rechaza, sin repetirlo.
        for name, enum in (
            ("kind", EvidenceKind),
            ("capability", Capability),
            ("field_name", ReviewField),
        ):
            value = getattr(self, name)
            if value is None:
                continue
            try:
                object.__setattr__(self, name, enum(value))
            except ValueError:
                raise ValidationError("valor de motivo no reconocido", field=name) from None

    @classmethod
    def from_stored(cls, data: Mapping[str, Any]) -> ReviewReason:
        """Lee un detalle guardado. Una clave de más se rechaza sin repetir nombre ni valor."""
        try:
            return cls(**data)
        except TypeError:
            raise ValidationError("valor de motivo no reconocido", field="reason_details") from None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "kind": None if self.kind is None else str(self.kind),
            "capability": None if self.capability is None else str(self.capability),
            "field_name": None if self.field_name is None else str(self.field_name),
        }


@dataclass(frozen=True, slots=True)
class ReviewCase:
    """Caso en la cola de revisión."""

    case_id: str
    tenant_id: str
    session_id: str
    priority: int
    state: str
    reasons: tuple[str, ...] = ()
    assigned_to: str | None = None
    sla_due_at: datetime | None = None
    resume_token: str = ""
    artifacts: tuple[ObjectRef, ...] = ()
    created_at: datetime | None = None
    #: Un detalle por motivo distinto; vacío en los casos anteriores a este campo.
    reason_details: tuple[ReviewReason, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewResolution:
    """Resolución emitida por un revisor humano."""

    case_id: str
    outcome: DecisionOutcome
    reviewer: str
    notes_digest: str = ""
    resolved_at: datetime | None = None
    evidence_refs: tuple[ObjectRef, ...] = field(default=())


class HumanReviewPort(abc.ABC):
    """Cola de revisión propia, idéntica en AWS y en GCP."""

    @abc.abstractmethod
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
        """Crea el caso. `reasons` son códigos estables, nunca texto libre con PII."""

    @abc.abstractmethod
    def next_case(self, tenant_id: TenantId, reviewer: str) -> ReviewCase | None:
        """Asigna el siguiente caso por prioridad y SLA. `None` si la cola está vacía.

        La asignación cambia el estado a `IN_REVIEW`: sin esa distinción no se
        puede medir tiempo de cola frente a tiempo de trabajo, ni detectar
        revisores que acaparan casos.
        """

    @abc.abstractmethod
    def release_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase:
        """Devuelve el caso a la cola (revisor liberado o SLA vencido).

        Un caso inexistente para el inquilino o ya resuelto lanza `DomainError`.
        """

    @abc.abstractmethod
    def resolve(
        self,
        tenant_id: TenantId,
        case_id: str,
        *,
        outcome: DecisionOutcome,
        reviewer: str,
        notes_digest: str = "",
    ) -> ReviewResolution:
        """Cierra el caso y sella la resolución en el log inmutable.

        Solo quien lo tiene asignado puede resolverlo: un caso inexistente para el inquilino,
        ya resuelto, sin asignar o de otro revisor lanza `DomainError`.
        """

    @abc.abstractmethod
    def get_case(self, tenant_id: TenantId, case_id: str) -> ReviewCase | None:
        """Recupera un caso por identificador dentro del alcance del tenant."""

    @abc.abstractmethod
    def discard_case(self, tenant_id: TenantId, case_id: str) -> None:
        """Borra un caso que no llegó a quedar ligado a una decisión guardada. Idempotente."""

    @abc.abstractmethod
    def discard_session_cases(self, tenant_id: TenantId, session_id: SessionId) -> int:
        """Borra todos los casos de una sesión (purga). Idempotente; devuelve cuántos."""

    @abc.abstractmethod
    def pending_count(self, tenant_id: TenantId) -> Mapping[str, int]:
        """Conteo por estado, para la métrica de cola y las alertas de SLA."""


__all__ = ["HumanReviewPort", "ReviewCase", "ReviewReason", "ReviewResolution"]
