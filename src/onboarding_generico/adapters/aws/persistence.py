"""Adaptadores de AWS: DynamoDB, S3 y Secrets Manager.

Esqueletos honestos: la firma es completa, el docstring explica el mapeo al
servicio real y el cuerpo lleva la llamada al SDK escrita. Se deja
`NotImplementedError` solo donde falta una **decisión de negocio**, no donde
falta código mecánico.

Modelo de datos (doc 03 §4): cuatro tablas, no una.

============================  =============================================
Tabla                         Propósito
============================  =============================================
``og-{env}-core``             Single-table del dominio, con GSI, TTL, stream
``og-{env}-capability-registry``  Catálogo de plataforma, sin prefijo de tenant
``og-{env}-locks``            Mutex distribuido con TTL y token de vallado
``og-{env}-keystore``         Claves por inquilino (ver `field_crypto`)
============================  =============================================

Toda PK del dominio empieza por ``TENANT#<tid>``, porque
`dynamodb:LeadingKeys` **no es retrofit-able** sin migración de datos. Todo
GSI lleva el tenant en su partition key: `LeadingKeys` protege la tabla base y
los LSI, pero **no los GSI**.
"""

from __future__ import annotations

import json
import operator
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from ...config import Settings
from ...domain.enums import ArtifactSlot, Capability, SessionState
from ...domain.events import AuditEvent
from ...domain.session import EXPIRABLE_STATES, OnboardingSession
from ...domain.value_objects import (
    ObjectRef,
    ProviderRef,
    SessionId,
    SubjectRef,
    TenantId,
)
from ...errors import (
    AuditSequenceConflictError,
    ConcurrencyError,
    ConfigurationError,
    IntegrityError,
    OnboardingError,
    ProviderUnavailableError,
    SessionNotFoundError,
    ValidationError,
)
from ...observability import (
    EVENT_TENANT_SCOPE_MISMATCH,
    get_logger,
    report_security_event,
    tenant_scope_error,
)
from ...ports.object_storage import ObjectStorage, PresignedUpload
from ...ports.provisioning import PublishedSpec
from ...ports.repository import (
    CLAIMS_SCOPE,
    CapabilityRegistryRepository,
    ExpiryPosition,
    FlowSpecRepository,
    IdempotencyStore,
    MutexLock,
    SessionPosition,
    SessionRepository,
)
from ...ports.secrets import SecretsProvider
from ..session_codec import (
    audit_event_from_document,
    audit_event_to_document,
    session_from_document,
    session_to_document,
)
from ._client import client, resource

if TYPE_CHECKING:  # pragma: no cover - solo para tipado
    from ...composer.spec import FlowSpec

#: Tope del JSON del agregado. DynamoDB admite 400 KB por ítem; el resto es margen para
#: claves, índices y atributos de cabecera.
MAX_AGGREGATE_BYTES: Final[int] = 350_000


#: `TransactWriteItems` admite 100 operaciones: una es la cabecera de la sesión.
MAX_AUDIT_EVENTS_PER_TRANSACTION: Final[int] = 99


def _version_condition(expected_version: int | None) -> dict[str, Any]:
    """Condición del bloqueo optimista sobre la cabecera (`version` es palabra reservada)."""
    if expected_version is None:
        return {}
    if expected_version == 0:
        return {"ConditionExpression": "attribute_not_exists(SK)"}
    return {
        "ConditionExpression": "#v = :v",
        "ExpressionAttributeNames": {"#v": "version"},
        "ExpressionAttributeValues": {":v": expected_version},
    }


def _typed_value(value: Any) -> dict[str, Any]:
    """Valor en el formato de bajo nivel de DynamoDB (el recurso de alto nivel no aplica)."""
    if value is None:
        return {"NULL": True}
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int | Decimal):
        return {"N": str(value)}
    if isinstance(value, str):
        return {"S": value}
    if isinstance(value, Mapping):
        return {"M": _typed(value)}
    if isinstance(value, list | tuple):
        return {"L": [_typed_value(element) for element in value]}
    raise TypeError(f"tipo no admitido en un ítem de DynamoDB: {type(value).__name__}")


def _typed(item: Mapping[str, Any]) -> dict[str, Any]:
    return {name: _typed_value(value) for name, value in item.items()}


def _typed_condition(condition: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(condition)
    if "ExpressionAttributeValues" in out:
        out["ExpressionAttributeValues"] = _typed(out["ExpressionAttributeValues"])
    return out


def _cancellation_codes(exc: Exception) -> list[str]:
    """Razones de cancelación de una transacción, una por operación y en su orden."""
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        reasons = response.get("CancellationReasons")
        if isinstance(reasons, Sequence):
            return [str(r.get("Code", "")) if isinstance(r, Mapping) else "" for r in reasons]
    return []


def _pk(tenant_id: TenantId) -> str:
    """Clave de partición del dominio. **Nunca lleva PII.**"""
    return f"TENANT#{tenant_id.value}"


def _sortable(moment: datetime) -> str:
    """Fecha UTC de ancho fijo: su orden de texto es el orden cronológico."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _subject_partition(tenant_id: TenantId, subject: SubjectRef) -> str:
    """Clave de partición de GSI4: las sesiones de un titular dentro de su inquilino.

    El `subject_ref` es el seudónimo opaco del requirente y ya se guarda en claro. Va al
    final y la consulta es por igualdad exacta: como `tenant_id` no admite `#`, ningún
    valor del seudónimo puede producir la clave de otro inquilino ni de otro titular.
    """
    return f"TENANT#{tenant_id.value}#SUBJECT#{subject.value}"


def _overdue_partition(tenant_id: TenantId) -> str:
    """Clave de partición de GSI5: las altas de un inquilino que todavía pueden vencer."""
    return f"TENANT#{tenant_id.value}#OVERDUE"


def _error_code(exc: Exception) -> str:
    """Código de error de AWS (`ClientError.response["Error"]["Code"]`), o vacío."""
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            return str(error.get("Code", ""))
    return ""


def catalog_item(
    capability: Capability,
    provider_id: str,
    version: str,
    *,
    country: str,
    document_type: str,
    active: bool,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fila del catálogo. La comparten el registro de proveedores y el aprovisionamiento."""
    return {
        "PK": f"CAPABILITY#{capability}",
        "SK": f"COUNTRY#{country}#DOCTYPE#{document_type}#V{version}#P{provider_id}",
        "provider_id": provider_id,
        "version": version,
        "country": country,
        "document_type": document_type,
        "active": active,
        "metadata": dict(metadata or {}),
    }


def binding_item(
    tenant_id: TenantId, capability: Capability, primary: str, fallbacks: Sequence[str]
) -> dict[str, Any]:
    """Vínculo de un inquilino con su cadena de proveedores."""
    return {
        "PK": _pk(tenant_id),
        "SK": f"CAP#{capability}#1",
        "primary_provider": primary,
        "fallbacks": list(fallbacks),
    }


class DynamoDbSessionRepository(SessionRepository):
    """Sesiones en la tabla single-table `og-{env}-core`.

    Patrones de acceso cubiertos (doc 03 §4.4): PA-03 (`Query` con
    `begins_with(SK,'SESSION#s')` para el agregado completo), PA-04 (`GetItem`
    de la cabecera), PA-05 (`UpdateItem` con
    `ConditionExpression: version = :v` para el bloqueo optimista), PA-08
    (`PutItem` con `attribute_not_exists(SK)` para el log append-only), PA-09
    (`Query` sobre GSI1 por estado), el listado por titular (`Query` sobre GSI4) y el de altas
    vencidas (`Query` sobre GSI5).

    Nota de contrato: **estas primitivas viven aquí y no en el puerto**. El
    puerto habla de sesiones y estados; si expusiera `begins_with`, el
    adaptador de Firestore sería inviable.
    """

    __slots__ = ("_settings", "_table_name")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._table_name = settings.resource_name("core")

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(self._table_name)

    def get(self, tenant_id: TenantId, session_id: SessionId) -> OnboardingSession:
        session = self.find(tenant_id, session_id)
        if session is None:
            raise SessionNotFoundError(
                "la sesión no existe dentro del alcance del tenant",
                tenant_id=tenant_id.value,
                session_id=session_id.value,
            )
        return session

    def find(self, tenant_id: TenantId, session_id: SessionId) -> OnboardingSession | None:
        """PA-04: `GetItem` con lectura consistente de la cabecera, que lleva el agregado."""
        response = self._table().get_item(
            Key={"PK": _pk(tenant_id), "SK": f"SESSION#{session_id.value}"},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            return None
        return session_from_document(json.loads(str(item["aggregate"])), tenant_id=tenant_id)

    def save(
        self, session: OnboardingSession, *, expected_version: int | None = None
    ) -> OnboardingSession:
        """Escritura con bloqueo optimista sobre `version` (PA-05).

        La sesión completa viaja en un solo ítem: el atributo `aggregate` es el JSON del
        códec (texto, porque el recurso de boto3 rechaza `float`). Las demás columnas son
        solo claves e índices. `expires_at` **no** se escribe: es el atributo de TTL de la
        tabla y un ítem de expediente nunca debe expirar solo.
        """
        item = self._session_item(session)
        kwargs: dict[str, Any] = {"Item": item, **_version_condition(expected_version)}
        try:
            self._table().put_item(**kwargs)
        except Exception as exc:
            if _error_code(exc) in {
                "ConditionalCheckFailedException",
                "TransactionConflictException",
            }:
                raise ConcurrencyError("otro escritor avanzó la versión de la sesión") from exc
            raise
        return session

    @staticmethod
    def _session_item(session: OnboardingSession) -> dict[str, Any]:
        """Ítem de la cabecera: claves, columnas de consulta y el agregado en texto."""
        document = session_to_document(session)
        aggregate = json.dumps(document, separators=(",", ":"), sort_keys=True)
        if len(aggregate.encode("utf-8")) > MAX_AGGREGATE_BYTES:
            raise ValidationError(
                "la sesión supera el tamaño máximo que cabe en un ítem de DynamoDB",
                field="aggregate",
                max_bytes=MAX_AGGREGATE_BYTES,
            )
        tenant = session.tenant_id.value
        item: dict[str, Any] = {
            "PK": _pk(session.tenant_id),
            "SK": f"SESSION#{session.session_id.value}",
            "state": str(session.state),
            "version": session.version,
            "created_at": document["created_at"],
            "session_expires_at": document["expires_at"],
            # GSI1: trabajo por estado. El tenant va en la PK del índice o
            # queda fuera del perímetro de `LeadingKeys`.
            "GSI1PK": f"TENANT#{tenant}#STATE#{session.state}",
            "GSI1SK": f"{_sortable(session.created_at)}#{session.session_id.value}",
            "aggregate": aggregate,
        }
        # GSI4: sesiones por titular. Cada guardado reemplaza el ítem completo, así que la
        # marca de purga, al no llevar estos atributos, sale del índice.
        if session.state is not SessionState.PURGED:
            item["GSI4PK"] = _subject_partition(session.tenant_id, session.subject)
            item["GSI4SK"] = item["GSI1SK"]
        # GSI5: índice disperso de lo que puede vencer. Al salir de esos estados, el guardado
        # reemplaza el ítem sin estos atributos y la sesión sale del índice (ADR-0025).
        if session.state in EXPIRABLE_STATES and session.expires_at is not None:
            item["GSI5PK"] = _overdue_partition(session.tenant_id)
            item["GSI5SK"] = f"{_sortable(session.expires_at)}#{session.session_id.value}"
        if session.external_ref:
            item["GSI2PK"] = f"TENANT#{tenant}#EXTREF"
            item["GSI2SK"] = session.external_ref
        return item

    @staticmethod
    def _audit_item(event: AuditEvent) -> dict[str, Any]:
        return {
            **audit_event_to_document(event),
            "PK": f"TENANT#{event.tenant_id}",
            "SK": f"AUDIT#{event.session_id}#{event.sequence:010d}",
        }

    def save_with_audit(
        self,
        session: OnboardingSession,
        events: Sequence[AuditEvent],
        *,
        expected_version: int | None = None,
        session_data: Mapping[str, Any] | None = None,
    ) -> OnboardingSession:
        """Guarda la sesión y sus eventos en una sola transacción (todo o nada).

        La cabecera va en la posición 0 con su condición de versión y cada evento en
        su propia posición, con `attribute_not_exists(SK)`. Al cancelarse, la razón
        de la posición 0 es un conflicto de versión; la de cualquier otra, una
        secuencia ya ocupada. Los datos de la sesión van al final, sin condición propia:
        los protege la de la cabecera. Sin eventos ni datos equivale a `save`.
        """
        for event in events:
            if event.tenant_id != session.tenant_id.value:
                raise tenant_scope_error(
                    "el evento no pertenece al inquilino de la sesión",
                    tenant_id=session.tenant_id.value,
                )
            if event.session_id != session.session_id.value:
                raise ValidationError("el evento pertenece a otra sesión", field="events")
        if not events and session_data is None:
            return self.save(session, expected_version=expected_version)
        # Los datos de sesión ocupan una posición de la transacción.
        limit = MAX_AUDIT_EVENTS_PER_TRANSACTION - (session_data is not None)
        if len(events) > limit:
            raise ValidationError(
                "demasiados eventos de auditoría para una sola transacción",
                field="events",
                max_events=limit,
            )
        header: dict[str, Any] = {
            "TableName": self._table_name,
            "Item": _typed(self._session_item(session)),
            **_typed_condition(_version_condition(expected_version)),
        }
        items: list[dict[str, Any]] = [{"Put": header}]
        for event in events:
            items.append(
                {
                    "Put": {
                        "TableName": self._table_name,
                        "Item": _typed(self._audit_item(event)),
                        "ConditionExpression": "attribute_not_exists(SK)",
                    }
                }
            )
        if session_data is not None:
            items.append(
                {
                    "Update": {
                        "TableName": self._table_name,
                        "Key": _typed(
                            {
                                "PK": _pk(session.tenant_id),
                                "SK": f"IDEM#{CLAIMS_SCOPE}#{session.session_id.value}",
                            }
                        ),
                        "UpdateExpression": "SET #r = :r",
                        "ExpressionAttributeNames": {"#r": "result"},
                        "ExpressionAttributeValues": _typed({":r": dict(session_data)}),
                    }
                }
            )
        try:
            client("dynamodb", self._settings.region).transact_write_items(TransactItems=items)
        except Exception as exc:
            if _error_code(exc) != "TransactionCanceledException":
                raise
            reasons = _cancellation_codes(exc)
            if reasons and reasons[0] == "ConditionalCheckFailed":
                raise ConcurrencyError("otro escritor avanzó la versión de la sesión") from exc
            if "ConditionalCheckFailed" in reasons[1:]:
                position = reasons.index("ConditionalCheckFailed", 1)
                raise AuditSequenceConflictError(
                    "otro escritor ya ocupó esa secuencia de auditoría",
                    sequence=events[position - 1].sequence,
                ) from exc
            if "TransactionConflict" in reasons:
                # Otra escritura concurrente tocó un ítem de la transacción: se reintenta.
                raise ConcurrencyError("otro escritor modificó la sesión a la vez") from exc
            raise
        return session

    def list_by_state(
        self,
        tenant_id: TenantId,
        state: SessionState,
        *,
        limit: int = 50,
        older_than: datetime | None = None,
        after: SessionPosition | None = None,
    ) -> tuple[OnboardingSession, ...]:
        """PA-09: `Query` paginada sobre GSI1, de la más antigua a la más reciente.

        El índice solo da identificadores: cada sesión se relee con `find` (lectura
        consistente) y se descarta si ya cambió de estado o desapareció, porque un GSI
        es eventualmente consistente.

        El límite inferior de `after` termina en `#`, que excluye a esa misma sesión porque el
        identificador tiene siempre 32 caracteres hexadecimales.
        """
        if limit <= 0:
            return ()
        names: dict[str, str] = {"#pk": "GSI1PK"}
        values: dict[str, Any] = {":pk": f"TENANT#{tenant_id.value}#STATE#{state}"}
        condition = "#pk = :pk"
        if older_than is not None:
            if older_than.tzinfo is None:
                raise ValidationError("older_than debe tener zona horaria", field="older_than")
            # Un `BETWEEN` invertido es un error, y en ese rango no hay nada.
            if after is not None and after.created_at >= older_than:
                return ()
            names["#sk"] = "GSI1SK"
            values[":older"] = _sortable(older_than)
        if after is not None:
            names["#sk"] = "GSI1SK"
            values[":after"] = f"{_sortable(after.created_at)}#{after.session_id.value}#"
        # La clave de orden admite una sola condición. Ninguna clave es igual a `:older`, que no
        # lleva `#`, así que los extremos incluidos de `BETWEEN` no agregan resultados.
        if after is not None and older_than is not None:
            condition += " AND #sk BETWEEN :after AND :older"
        elif after is not None:
            condition += " AND #sk > :after"
        elif older_than is not None:
            condition += " AND #sk < :older"
        found: list[OnboardingSession] = []
        start_key: dict[str, Any] | None = None
        while len(found) < limit:
            kwargs: dict[str, Any] = {
                "IndexName": "GSI1",
                "KeyConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
                "ScanIndexForward": True,
                "Limit": limit - len(found),
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._table().query(**kwargs)
            for item in response.get("Items", []):
                session = self.find(tenant_id, SessionId(str(item["SK"]).split("#", 1)[1]))
                if session is not None and session.state is state:
                    found.append(session)
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
        return tuple(found[:limit])

    def list_overdue(
        self,
        tenant_id: TenantId,
        *,
        now: datetime,
        limit: int = 50,
        after: ExpiryPosition | None = None,
    ) -> tuple[ExpiryPosition, ...]:
        """`Query` paginada sobre GSI5 (`KEYS_ONLY`), de la que venció antes a la más reciente.

        La fecha sale de la clave del índice y el identificador, de la clave de la tabla. El
        límite superior termina en `$`, que sigue a `#`: incluye todo lo que vence en `now`. El
        inferior de `after` termina en `#`, que excluye a esa misma sesión.
        """
        if now.tzinfo is None:
            raise ValidationError("now debe tener zona horaria", field="now")
        # Un `BETWEEN` invertido es un error, y en ese rango no hay nada.
        if limit <= 0 or (after is not None and after.expires_at > now):
            return ()
        values: dict[str, Any] = {
            ":pk": _overdue_partition(tenant_id),
            ":upper": f"{_sortable(now)}$",
        }
        condition = "#pk = :pk AND #sk < :upper"
        if after is not None:
            values[":after"] = f"{_sortable(after.expires_at)}#{after.session_id.value}#"
            condition = "#pk = :pk AND #sk BETWEEN :after AND :upper"
        kwargs: dict[str, Any] = {
            "IndexName": "GSI5",
            "KeyConditionExpression": condition,
            "ExpressionAttributeNames": {"#pk": "GSI5PK", "#sk": "GSI5SK"},
            "ExpressionAttributeValues": values,
            "ScanIndexForward": True,
        }
        found: list[ExpiryPosition] = []
        while len(found) < limit:
            response = self._table().query(**kwargs, Limit=limit - len(found))
            for item in response.get("Items", []):
                found.append(
                    ExpiryPosition(
                        datetime.fromisoformat(str(item["GSI5SK"]).split("#", 1)[0]),
                        SessionId(str(item["SK"]).split("#", 1)[1]),
                    )
                )
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        return tuple(found[:limit])

    def list_by_subject(
        self, tenant_id: TenantId, subject: SubjectRef
    ) -> tuple[OnboardingSession, ...]:
        """`Query` paginada completa sobre GSI4 (`KEYS_ONLY`), sin límite.

        El índice solo da identificadores: cada sesión se relee con `find` (lectura
        consistente, en la partición del inquilino) y solo se devuelve si es de ese
        inquilino y de ese titular y no está purgada. Un GSI es eventualmente
        consistente: una sesión recién creada puede no aparecer todavía.
        """
        kwargs: dict[str, Any] = {
            "IndexName": "GSI4",
            "KeyConditionExpression": "GSI4PK = :pk",
            "ExpressionAttributeValues": {":pk": _subject_partition(tenant_id, subject)},
        }
        found: list[OnboardingSession] = []
        while True:
            response = self._table().query(**kwargs)
            for item in response.get("Items", []):
                session = self.find(tenant_id, SessionId(str(item["SK"]).split("#", 1)[1]))
                if (
                    session is not None
                    and session.tenant_id == tenant_id
                    and session.subject == subject
                    and session.state is not SessionState.PURGED
                ):
                    found.append(session)
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
            kwargs["ExclusiveStartKey"] = start_key
        found.sort(key=lambda s: (s.created_at, s.session_id.value))
        return tuple(found)

    def find_by_external_ref(
        self, tenant_id: TenantId, external_ref: str
    ) -> OnboardingSession | None:
        """PA-10: `Query` sobre GSI2 con la referencia del requirente."""
        response = self._table().query(
            IndexName="GSI2",
            KeyConditionExpression="GSI2PK = :pk AND GSI2SK = :ref",
            ExpressionAttributeValues={
                ":pk": f"TENANT#{tenant_id.value}#EXTREF",
                ":ref": external_ref,
            },
            Limit=1,
        )
        items = response.get("Items", [])
        if not items:
            return None
        session = self.find(tenant_id, SessionId(str(items[0]["SK"]).split("#", 1)[1]))
        if session is None or session.external_ref != external_ref:
            return None
        return session

    def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """PA-08: `PutItem` condicional.

        IAM **no** impide modificar ni borrar eventos: los roles de la API y de la purga tienen
        esos permisos sobre la tabla, y un `Deny` no puede filtrar por clave de ordenación. Hoy
        protegen solo esta escritura condicional y el encadenamiento de hash. El `Deny` y la copia
        inalterable son requisito previo a producción (ADR-0015).

        La clave `AUDIT#<sid>#<seq:010d>` no lleva fecha: dos escritores con la misma
        secuencia chocan en la misma clave y el perdedor recibe
        `AuditSequenceConflictError`, en vez de crear un eslabón bifurcado.
        """
        item = self._audit_item(event)
        try:
            self._table().put_item(Item=item, ConditionExpression="attribute_not_exists(SK)")
        except Exception as exc:
            code = _error_code(exc)
            if code == "ConditionalCheckFailedException":
                raise AuditSequenceConflictError(
                    "otro escritor ya ocupó esa secuencia de auditoría",
                    sequence=event.sequence,
                ) from exc
            if code == "TransactionConflictException":
                raise ConcurrencyError("otro escritor modificó la sesión a la vez") from exc
            raise
        return event

    def audit_trail(self, tenant_id: TenantId, session_id: SessionId) -> tuple[AuditEvent, ...]:
        """PA-16: `Query` paginada con `begins_with(SK,'AUDIT#<sid>#')`, ordenada por secuencia.

        El relleno con ceros de la secuencia hace que el orden de la clave sea el orden
        numérico. No verifica la cadena de hash: eso lo hace quien sella el expediente.
        """
        events: list[AuditEvent] = []
        start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
                "ExpressionAttributeValues": {
                    ":pk": _pk(tenant_id),
                    ":prefix": f"AUDIT#{session_id.value}#",
                },
                "ScanIndexForward": True,
                "ConsistentRead": True,
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._table().query(**kwargs)
            events.extend(audit_event_from_document(item) for item in response.get("Items", []))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
        events.sort(key=lambda e: e.sequence)
        return tuple(events)

    def list_session_ids(self, tenant_id: TenantId, *, limit: int = 1000) -> tuple[SessionId, ...]:
        """Identificadores de sesión: solo las cabeceras `SESSION#<sid>`, paginado."""
        ids: list[SessionId] = []
        start_key: dict[str, Any] | None = None
        while len(ids) < limit:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :prefix)",
                "ExpressionAttributeValues": {":pk": _pk(tenant_id), ":prefix": "SESSION#"},
                "ProjectionExpression": "SK",
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._table().query(**kwargs)
            for item in response.get("Items", []):
                sort_key = str(item["SK"])
                if "#" in sort_key.split("#", 1)[1]:
                    continue  # ítem hijo (paso, artefacto…), no una cabecera
                ids.append(SessionId(sort_key.split("#", 1)[1]))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                break
        return tuple(ids[:limit])


class DynamoDbCapabilityRegistry(CapabilityRegistryRepository):
    """Catálogo en `og-{env}-capability-registry`.

    `PK = CAPABILITY#<id>`, `SK = COUNTRY#…#DOCTYPE#…#V<n>#P<proveedor>` (PA-17). El
    proveedor va en la clave para que dos proveedores con la misma versión no se pisen.
    Esta tabla **no lleva prefijo de tenant** y por eso queda fuera de la política de
    `LeadingKeys`: es catálogo de plataforma, no dato de tenant. Los vínculos
    tenant→proveedor sí viven en `og-{env}-core` con `SK = CAP#<id>#<version>`.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _catalog_table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("capability-registry")
        )

    def _catalog_items(self, capability: Capability) -> list[Mapping[str, Any]]:
        """Todas las filas de una capacidad, paginadas. El catálogo es pequeño."""
        items: list[Mapping[str, Any]] = []
        start_key: dict[str, Any] | None = None
        while True:
            kwargs: dict[str, Any] = {
                "KeyConditionExpression": "PK = :pk",
                "ExpressionAttributeValues": {":pk": f"CAPABILITY#{capability}"},
                "ConsistentRead": True,
            }
            if start_key is not None:
                kwargs["ExclusiveStartKey"] = start_key
            response = self._catalog_table().query(**kwargs)
            items.extend(response.get("Items", []))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return items

    def register_provider(
        self,
        capability: Capability,
        provider: ProviderRef,
        *,
        countries: Sequence[str],
        document_types: Sequence[str],
        active: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Alta o actualización: el último registro de un proveedor reemplaza al anterior."""
        table = self._catalog_table()
        written: set[str] = set()
        for country in countries:
            for document_type in document_types:
                row = catalog_item(
                    capability,
                    provider.provider_id,
                    provider.version,
                    country=country,
                    document_type=document_type,
                    active=active,
                    metadata=metadata,
                )
                table.put_item(Item=row)
                written.add(row["SK"])
        # Se borra después de escribir: un fallo a mitad no deja al proveedor sin cobertura.
        for item in self._catalog_items(capability):
            if item["provider_id"] == provider.provider_id and item["SK"] not in written:
                table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})

    def list_providers(
        self,
        capability: Capability,
        *,
        country: str | None = None,
        document_type: str | None = None,
        only_active: bool = True,
    ) -> tuple[ProviderRef, ...]:
        """Proveedores que cubren país y documento (`*` cubre todo), sin repetir."""
        found: dict[str, ProviderRef] = {}
        for item in self._catalog_items(capability):
            if only_active and not item.get("active", True):
                continue
            if country is not None and item["country"] not in {country, "*"}:
                continue
            if document_type is not None and item["document_type"] not in {document_type, "*"}:
                continue
            provider_id = str(item["provider_id"])
            found[provider_id] = ProviderRef(provider_id, str(item["version"]))
        return tuple(found.values())

    def is_registered(self, capability: Capability, provider_id: str) -> bool:
        return any(
            p.provider_id == provider_id for p in self.list_providers(capability, only_active=False)
        )

    def is_active(self, capability: Capability, provider_id: str) -> bool:
        return any(p.provider_id == provider_id for p in self.list_providers(capability))

    def bind_tenant(
        self,
        tenant_id: TenantId,
        capability: Capability,
        *,
        primary: str,
        fallbacks: Sequence[str] = (),
    ) -> None:
        resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("core")
        ).put_item(Item=binding_item(tenant_id, capability, primary, fallbacks))

    def resolve_provider(
        self, tenant_id: TenantId, capability: Capability, *, country: str, document_type: str
    ) -> tuple[ProviderRef, ...]:
        """PA-02 + PA-17: cadena del tenant filtrada por la cobertura del catálogo.

        Mismo criterio que el adaptador en memoria (`docs/04` §9): un proveedor de la cadena
        que esté inactivo o no cubra el país o el documento no es un candidato.
        """
        response = (
            resource("dynamodb", self._settings.region)
            .Table(self._settings.resource_name("core"))
            .get_item(Key={"PK": _pk(tenant_id), "SK": f"CAP#{capability}#1"}, ConsistentRead=True)
        )
        binding = response.get("Item")
        if not binding:
            return ()
        covering = {
            p.provider_id: p
            for p in self.list_providers(capability, country=country, document_type=document_type)
        }
        chain = (str(binding["primary_provider"]), *(str(f) for f in binding["fallbacks"]))
        return tuple(covering[provider_id] for provider_id in chain if provider_id in covering)

    def tenant_capabilities(self, tenant_id: TenantId) -> tuple[Capability, ...]:
        from boto3.dynamodb.conditions import Key

        response = (
            resource("dynamodb", self._settings.region)
            .Table(self._settings.resource_name("core"))
            .query(
                KeyConditionExpression=Key("PK").eq(_pk(tenant_id)) & Key("SK").begins_with("CAP#")
            )
        )
        return tuple(
            Capability(str(item["SK"]).split("#")[1]) for item in response.get("Items", [])
        )


class DynamoDbMutexLock(MutexLock):
    """Mutex en `og-{env}-locks` (PA-18).

    `PutItem` condicional sobre `LOCK#<tenant>#<recurso>` con TTL. El testigo es
    opaco, distinto en cada adquisición, y solo sirve para que libere el cerrojo
    quien lo recibió. `release` devuelve `False` solo si el testigo ya no era el
    vigente; cualquier otro error del almacén se propaga.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("locks")
        )

    def acquire(self, tenant_id: TenantId, resource_name: str, *, ttl_seconds: int = 60) -> str:
        import time
        from uuid import uuid4

        from ...errors import LockAcquisitionError

        now = int(time.time())
        fence = uuid4().hex
        try:
            self._table().put_item(
                Item={
                    "PK": f"LOCK#{tenant_id.value}#{resource_name}",
                    "fence_token": fence,
                    "expires_at": now + ttl_seconds,
                },
                # `fence_token = :t` admite el reintento del SDK de una escritura ya aplicada:
                # el testigo es un `uuid4` propio de esta llamada.
                ConditionExpression=(
                    "attribute_not_exists(PK) OR expires_at <= :now OR fence_token = :t"
                ),
                ExpressionAttributeValues={":now": now, ":t": fence},
            )
        except Exception as exc:
            # Solo la condición fallida significa ocupado; cualquier otro fallo se propaga.
            if _error_code(exc) != "ConditionalCheckFailedException":
                raise
            raise LockAcquisitionError(
                "el recurso está bloqueado por otro titular",
                tenant_id=tenant_id.value,
                resource=resource_name,
            ) from exc
        return fence

    def release(self, tenant_id: TenantId, resource_name: str, token: str) -> bool:
        try:
            self._table().delete_item(
                Key={"PK": f"LOCK#{tenant_id.value}#{resource_name}"},
                ConditionExpression="fence_token = :t",
                ExpressionAttributeValues={":t": token},
            )
        except Exception as exc:
            if _error_code(exc) != "ConditionalCheckFailedException":
                raise
            return False
        return True

    def is_held(self, tenant_id: TenantId, resource_name: str) -> bool:
        """Exige `GetItem` sobre la tabla de cerrojos; ningún rol lo tiene y ningún caso de
        uso lo llama.
        """
        import time

        response = self._table().get_item(
            Key={"PK": f"LOCK#{tenant_id.value}#{resource_name}"}, ConsistentRead=True
        )
        item = response.get("Item")
        return bool(item and int(item.get("expires_at", 0)) > int(time.time()))


class DynamoDbIdempotencyStore(IdempotencyStore):
    """Claves de idempotencia con TTL (PA-13).

    **El único uso legítimo del TTL** en este diseño: los ítems del expediente
    nunca llevan `expires_at`, porque su borrado lo gobierna la política de
    retención, no una caducidad técnica.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("core")
        )

    def reserve(
        self, tenant_id: TenantId, scope: str, key: str, *, ttl_seconds: int = 86_400
    ) -> bool:
        import time

        try:
            self._table().put_item(
                Item={
                    "PK": _pk(tenant_id),
                    "SK": f"IDEM#{scope}#{key}",
                    "expires_at": int(time.time()) + ttl_seconds,
                },
                ConditionExpression="attribute_not_exists(SK)",
            )
        except Exception as exc:
            # Solo la condición fallida significa reservada; cualquier otro fallo se propaga.
            if _error_code(exc) != "ConditionalCheckFailedException":
                raise
            return False
        return True

    def result_for(self, tenant_id: TenantId, scope: str, key: str) -> Mapping[str, Any] | None:
        # Lectura consistente: la API decide con la constancia de baja recién escrita.
        response = self._table().get_item(
            Key={"PK": _pk(tenant_id), "SK": f"IDEM#{scope}#{key}"}, ConsistentRead=True
        )
        item = response.get("Item")
        return dict(item.get("result", {})) if item and "result" in item else None

    def record_result(
        self, tenant_id: TenantId, scope: str, key: str, result: Mapping[str, Any]
    ) -> None:
        self._table().update_item(
            Key={"PK": _pk(tenant_id), "SK": f"IDEM#{scope}#{key}"},
            UpdateExpression="SET #r = :r",
            ExpressionAttributeNames={"#r": "result"},
            ExpressionAttributeValues={":r": dict(result)},
        )

    def replace_result(
        self,
        tenant_id: TenantId,
        scope: str,
        key: str,
        result: Mapping[str, Any],
        *,
        expected: Mapping[str, Any] | None,
    ) -> bool:
        values: dict[str, Any] = {":r": dict(result)}
        if expected is None:
            condition = "attribute_not_exists(#r)"
        else:
            condition = "#r = :expected"
            values[":expected"] = dict(expected)
        try:
            self._table().update_item(
                Key={"PK": _pk(tenant_id), "SK": f"IDEM#{scope}#{key}"},
                UpdateExpression="SET #r = :r",
                ConditionExpression=condition,
                ExpressionAttributeNames={"#r": "result"},
                ExpressionAttributeValues=values,
            )
        except Exception as exc:
            if _error_code(exc) != "ConditionalCheckFailedException":
                raise
            # Un reintento del SDK falla la condición si la primera escritura sí entró.
            return self.result_for(tenant_id, scope, key) == dict(result)
        return True


class DynamoDbFlowSpecRepository(FlowSpecRepository):
    """Specs publicadas: cabecera en DynamoDB, artefactos compilados en S3.

    `PK = SPEC#<tenant_o_GLOBAL>`, `SK = FLOW#<clave>#v<semver>` (PA-15). El
    ASL y el YAML compilados van a S3 porque el límite de ítem de DynamoDB son
    400 KB y una definición de máquina de estados puede acercarse a 1 MB.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _specs_bucket(self) -> str:
        if not self._settings.specs_bucket:
            raise ConfigurationError(
                "falta OG_SPECS_BUCKET: no hay depósito de especificaciones configurado",
                variable="OG_SPECS_BUCKET",
            )
        return self._settings.specs_bucket

    def publish(self, document: Mapping[str, Any]) -> str:
        """Publica una versión inmutable.

        El objeto de S3 se nombra por su hash, así que una republicación rechazada por la
        condición de la cabecera no toca el contenido publicado: queda un objeto huérfano
        que ninguna lectura sirve.
        """
        spec = self.upload(document)
        self._table().put_item(
            Item=self.header_item(spec), ConditionExpression="attribute_not_exists(SK)"
        )
        return spec.content_hash

    def upload(self, document: Mapping[str, Any]) -> FlowSpec:
        """Sube el documento a S3. Sin su cabecera, ninguna lectura lo sirve."""
        from ...composer.spec import FlowSpec

        spec = FlowSpec.parse(document)
        bucket = self._specs_bucket()
        client("s3", self._settings.region).put_object(
            Bucket=bucket,
            Key=self._object_key(spec.key, spec.version, spec.content_hash),
            Body=json.dumps(document).encode("utf-8"),
            ContentType="application/json",
        )
        return spec

    @staticmethod
    def header_item(spec: FlowSpec) -> dict[str, Any]:
        """Cabecera que hace visible una versión subida."""
        resolution = spec.resolution
        return {
            "PK": f"SPEC#{spec.tenant}",
            "SK": f"FLOW#{spec.key}#v{spec.version}",
            "content_hash": spec.content_hash,
            "resolution": {
                "countries": list(resolution.countries),
                "document_types": list(resolution.document_types),
                "tiers": list(resolution.tiers),
            },
            "state": "PUBLISHED",
        }

    def _table(self) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name("core")
        )

    @staticmethod
    def _object_key(key: str, version: str, content_hash: str) -> str:
        return f"{key}/{version}/{content_hash}.json"

    def _header(self, key: str, version: str) -> Mapping[str, Any] | None:
        response = self._table().get_item(
            Key={"PK": f"SPEC#{key.split(':', 1)[0]}", "SK": f"FLOW#{key}#v{version}"},
            ConsistentRead=True,
        )
        item: Mapping[str, Any] | None = response.get("Item")
        return item

    def _load(self, key: str, version: str, content_hash: str) -> Mapping[str, Any]:
        """Lee el documento y comprueba que es el que la cabecera dice; si no, no se sirve."""
        from ...composer.spec import FlowSpec

        bucket = self._specs_bucket()
        try:
            response = client("s3", self._settings.region).get_object(
                Bucket=bucket, Key=self._object_key(key, version, content_hash)
            )
        except Exception as exc:
            if _error_code(exc) == "NoSuchKey":
                raise IntegrityError("falta el documento de una spec publicada", key=key) from exc
            raise
        document: dict[str, Any] = json.loads(response["Body"].read())
        if FlowSpec.parse(document).content_hash != content_hash:
            raise IntegrityError("el contenido de la spec no coincide con el publicado", key=key)
        return document

    def get_version(self, key: str, version: str) -> Mapping[str, Any] | None:
        self._specs_bucket()
        header = self._header(key, version)
        if header is None:
            return None
        return self._load(key, version, str(header["content_hash"]))

    def published(self) -> Iterator[PublishedSpec]:
        """Specs publicadas, sin leer todavía su contenido (lo hace `load`).

        Se enumera S3 y no la tabla: las cabeceras están repartidas en una partición por
        inquilino y `Scan` está denegado. Un objeto sin cabecera que lo nombre se ignora.
        """
        bucket = self._specs_bucket()
        s3 = client("s3", self._settings.region)
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket}
            if token is not None:
                kwargs["ContinuationToken"] = token
            page = s3.list_objects_v2(**kwargs)
            for entry in page.get("Contents", []):
                parts = str(entry["Key"]).split("/")
                if len(parts) != 3 or not parts[2].endswith(".json"):
                    continue
                key, version, content_hash = parts[0], parts[1], parts[2].removesuffix(".json")
                header = self._header(key, version)
                if header is None or header.get("content_hash") != content_hash:
                    continue
                yield PublishedSpec(
                    key=key,
                    version=version,
                    resolution=header.get("resolution"),
                    load=partial(self._load, key, version, content_hash),
                )
            if not page.get("IsTruncated"):
                return
            token = str(page["NextContinuationToken"])

    def list_all(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(entry.load() for entry in self.published())

    def list_versions(self, key: str) -> tuple[str, ...]:
        from boto3.dynamodb.conditions import Key

        tenant = key.split(":", 1)[0]
        response = (
            resource("dynamodb", self._settings.region)
            .Table(self._settings.resource_name("core"))
            .query(
                KeyConditionExpression=Key("PK").eq(f"SPEC#{tenant}")
                & Key("SK").begins_with(f"FLOW#{key}#v"),
                ScanIndexForward=True,
            )
        )
        return tuple(str(item["SK"]).rsplit("#v", 1)[-1] for item in response.get("Items", []))


#: Ranuras biométricas (valores de `ArtifactSlot`); el resto va al depósito de documentos.
_BIOMETRIC_SLOTS: Final[frozenset[str]] = frozenset(
    {
        str(ArtifactSlot.SELFIE),
        str(ArtifactSlot.LIVENESS_VIDEO),
        str(ArtifactSlot.LIVENESS_REFERENCE),
    }
)


class S3ObjectStorage(ObjectStorage):
    """Artefactos en S3 con prefijo de tenant y cifrado en reposo con KMS."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _bucket_for_key(self, key: str) -> str:
        """Depósito de un objeto según la ranura que dice su clave.

        Regla: se toma el último segmento de la clave, se corta en el primer ``-`` (el
        intento de la foto de referencia: ``LIVENESS_REFERENCE-2``) y, si el resultado es
        ``SELFIE``, ``LIVENESS_VIDEO`` o ``LIVENESS_REFERENCE``, el objeto es biométrico y va
        al depósito de biometría. Todo lo demás (frente, dorso, comprobante) va al de
        documentos. La misma función sirve a escritura, lectura, URL prefirmada y borrado, y
        depende solo de la clave, así que no puede diverger entre operaciones.
        """
        slot = key.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0]
        if slot in _BIOMETRIC_SLOTS:
            return self._settings.biometrics_bucket_name
        return self._settings.artifact_bucket

    def _all_buckets(self) -> tuple[str, ...]:
        """Los depósitos del adaptador, sin repetir (pueden ser el mismo)."""
        names = (self._settings.artifact_bucket, self._settings.biometrics_bucket_name)
        return tuple(dict.fromkeys(names))

    def _kms_key_arn(self) -> str:
        """ARN que la política del bucket exige en `SSEKMSKeyId`; un alias es rechazado."""
        arn = self._settings.storage_kms_key_arn
        if not arn.startswith("arn:"):
            raise ConfigurationError(
                "falta OG_STORAGE_KMS_KEY_ARN: el bucket exige el ARN de la clave, no un alias",
                variable="OG_STORAGE_KMS_KEY_ARN",
            )
        return arn

    @staticmethod
    def _scoped(tenant_id: TenantId, key: str) -> str:
        prefix = f"tenants/{tenant_id.value}/"
        cleaned = key.lstrip("/")
        return cleaned if cleaned.startswith(prefix) else prefix + cleaned

    @staticmethod
    def _in_scope(tenant_id: TenantId, key: str) -> bool:
        """La clave está bajo `tenants/<t>/` y no tiene segmentos `..` ni `.`."""
        if not key.startswith(f"tenants/{tenant_id.value}/"):
            return False
        return not any(part in {"..", "."} for part in key.replace("\\", "/").split("/"))

    @staticmethod
    def _report_foreign_ref(tenant_id: TenantId) -> None:
        """Señal para las operaciones que descartan la referencia sin lanzar error."""
        report_security_event(
            EVENT_TENANT_SCOPE_MISMATCH,
            tenant_id=tenant_id.value,
            detail="referencia fuera del alcance del comercio",
        )

    def _require_scope(self, tenant_id: TenantId, key: str) -> None:
        if not self._in_scope(tenant_id, key):
            raise tenant_scope_error(
                "la referencia apunta fuera del alcance del tenant", tenant_id=tenant_id.value
            )

    def put(
        self,
        tenant_id: TenantId,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectRef:
        import hashlib

        scoped = self._scoped(tenant_id, key)
        digest = hashlib.sha256(data).hexdigest()
        bucket = self._bucket_for_key(scoped)
        client("s3", self._settings.region).put_object(
            Bucket=bucket,
            Key=scoped,
            Body=data,
            ContentType=content_type,
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self._kms_key_arn(),
            # El tenant viaja como metadato para el análisis forense; el
            # aislamiento real lo da el AAD del cifrado de sobre.
            Metadata={"tenant-id": tenant_id.value, **dict(metadata or {})},
        )
        return ObjectRef.build(
            scheme="s3",
            bucket=bucket,
            key=scoped,
            sha256=digest,
            size_bytes=len(data),
            content_type=content_type,
        )

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        import hashlib

        from ...errors import ObjectNotFoundError

        self._require_scope(tenant_id, ref.key)
        bucket = self._bucket_for_key(ref.key)
        # Fuera del `try`: si falta el SDK debe verse `MissingDependencyError`.
        s3 = client("s3", self._settings.region)
        try:
            response = s3.get_object(Bucket=bucket, Key=ref.key)
        except Exception as exc:
            if not self._is_missing(exc, bucket, ref.key):
                raise self._read_failure(exc) from None
            raise ObjectNotFoundError("el objeto no existe", key=ref.key) from exc
        data = self._read_bounded(response["Body"], ref.key)
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise IntegrityError(
                "el sha256 del objeto no coincide con el declarado (invariante I6)", key=ref.key
            )
        return data

    def _is_missing(self, exc: Exception, bucket: str, key: str) -> bool:
        """Indica si el error de lectura significa que el objeto no existe.

        Sin `s3:ListBucket` sobre la petición, S3 puede responder 403 por un objeto ausente.
        Por eso un 403 se confirma con un listado de la clave: solo cuenta como ausente si el
        listado responde y no la contiene. Cualquier otra falla la informa el llamador.

        Límite: `HeadObject` no trae cuerpo de error, así que un depósito inexistente responde
        `404` y cuenta como objeto ausente.
        """
        code = _error_code(exc)
        if code in {"404", "NoSuchKey", "NoSuchVersion", "NotFound"}:
            return True
        if code not in {"403", "AccessDenied", "Forbidden"}:
            return False
        s3 = client("s3", self._settings.region)
        try:
            page = s3.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
        except Exception:
            return False
        return all(entry.get("Key") != key for entry in page.get("Contents", ()))

    @staticmethod
    def _read_failure(exc: Exception) -> ProviderUnavailableError:
        """Error propio de una lectura fallida, sin el texto del SDK.

        Ese texto puede citar ARN, depósito y clave: solo se registra el código. Se lanza con
        `from None` para que la cadena de excepciones no lo arrastre. Un código con otra forma
        que la esperada tampoco se registra.
        """
        code = _error_code(exc)
        if not re.fullmatch(r"[A-Za-z0-9.]{1,64}", code):
            code = "sin_codigo"
        get_logger("adapters.aws.storage").warning("lectura de S3 fallida", error_code=code)
        return ProviderUnavailableError("S3 no respondió al leer el objeto", provider_id="s3")

    def _read_bounded(self, body: Any, key: str) -> bytes:
        """Contenido del objeto, sin traer a memoria más de un byte por encima del tope.

        La URL de subida de S3 no limita el tamaño: se comprueba aquí, antes del hash.
        """
        limit = self._settings.max_artifact_bytes
        data: bytes = body.read(limit + 1)
        if len(data) > limit:
            raise ValidationError(
                "el objeto supera el tamaño máximo admitido",
                key=key,
                max_bytes=limit,
            )
        return data

    def exists(self, tenant_id: TenantId, ref: ObjectRef) -> bool:
        if not self._in_scope(tenant_id, ref.key):
            self._report_foreign_ref(tenant_id)
            return False
        bucket = self._bucket_for_key(ref.key)
        s3 = client("s3", self._settings.region)
        try:
            head = s3.head_object(Bucket=bucket, Key=ref.key)
        except Exception as exc:
            if not self._is_missing(exc, bucket, ref.key):
                raise self._read_failure(exc) from None
            return False
        # Una marca de sellado (vacía) no es un artefacto.
        return bool(head.get("ContentLength") != 0)

    def presign_put(
        self,
        tenant_id: TenantId,
        key: str,
        *,
        ttl_seconds: int = 900,
        content_type: str = "application/octet-stream",
        max_bytes: int | None = None,
    ) -> PresignedUpload:
        scoped_key = self._scoped(tenant_id, key)
        kms_key = self._kms_key_arn()
        params: dict[str, Any] = {
            "Bucket": self._bucket_for_key(scoped_key),
            "Key": scoped_key,
            "ContentType": content_type,
            "ServerSideEncryption": "aws:kms",
            "SSEKMSKeyId": kms_key,
            # Una sola escritura: una segunda carga a la misma clave recibe 412. La cabecera
            # queda firmada, así que el cliente no puede omitirla.
            "IfNoneMatch": "*",
        }
        url: str = client("s3", self._settings.region).generate_presigned_url(
            "put_object", Params=params, ExpiresIn=ttl_seconds
        )
        # Las mismas que quedan firmadas. El ARN viaja porque la política del depósito exige
        # la cabecera de la clave en cada carga.
        headers = {
            "Content-Type": content_type,
            "If-None-Match": "*",
            "x-amz-server-side-encryption": "aws:kms",
            "x-amz-server-side-encryption-aws-kms-key-id": kms_key,
        }
        return PresignedUpload(url, headers)

    def presign_get(self, tenant_id: TenantId, ref: ObjectRef, *, ttl_seconds: int = 900) -> str:
        self._require_scope(tenant_id, ref.key)
        url: str = client("s3", self._settings.region).generate_presigned_url(
            "get_object",
            Params={"Bucket": self._bucket_for_key(ref.key), "Key": ref.key},
            ExpiresIn=ttl_seconds,
        )
        return url

    def delete_many(self, tenant_id: TenantId, refs: Sequence[ObjectRef]) -> int:
        """Borra **todas las versiones y marcadores** de cada clave pedida (y solo de ella).

        Devuelve cuántas claves quedaron sin ningún error de borrado. Las claves fuera del
        alcance del tenant se omiten.
        """
        s3 = client("s3", self._settings.region)
        done = 0
        keys = dict.fromkeys(r.key for r in refs)
        owned = [key for key in keys if self._in_scope(tenant_id, key)]
        if len(owned) < len(keys):
            self._report_foreign_ref(tenant_id)
        for key in owned:
            _, failed = self._purge_versions(
                s3, self._bucket_for_key(key), key, partial(operator.eq, key)
            )
            done += 0 if failed else 1
        return done

    def delete_session_slot(
        self, tenant_id: TenantId, session_id: SessionId, slot: ArtifactSlot
    ) -> int:
        """Borra versiones y marcadores de la ranura y de sus variantes en los dos depósitos."""
        base = self._scoped(tenant_id, f"sessions/{session_id.value}/{slot}")
        s3 = client("s3", self._settings.region)
        deleted = 0
        failed = 0
        for bucket in self._all_buckets():
            done, errors = self._purge_versions(
                s3, bucket, base, lambda key: key == base or key.startswith(f"{base}-")
            )
            deleted += done
            failed += errors
        if failed:
            raise OnboardingError(
                "no se pudieron borrar todos los objetos de la ranura",
                tenant_id=tenant_id.value,
                failed=failed,
            )
        return deleted

    def seal_upload(self, tenant_id: TenantId, key: str) -> None:
        """Escribe una marca vacía y borra todas las versiones con contenido de la clave.

        Nunca borra otra marca: dos sellados a la vez no pueden dejar la clave abierta. Una
        marca de más es inofensiva y la limpia una regla de ciclo de vida.

        La marca va primero: desde que existe, la condición `If-None-Match` firmada en la URL
        rechaza cualquier carga del cliente (412), y la que haya llegado antes es una versión
        anterior que el borrado elimina.
        """
        scoped = self._scoped(tenant_id, key)
        bucket = self._bucket_for_key(scoped)
        s3 = client("s3", self._settings.region)
        s3.put_object(
            Bucket=bucket,
            Key=scoped,
            Body=b"",
            ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self._kms_key_arn(),
        )
        _, failed = self._purge_versions(
            s3, bucket, scoped, partial(operator.eq, scoped), spare_marks=True
        )
        if failed:
            raise OnboardingError(
                "no se pudo sellar la clave de subida", tenant_id=tenant_id.value, failed=failed
            )

    @staticmethod
    def _purge_versions(
        s3: Any, bucket: str, prefix: str, keep: Callable[[str], bool], spare_marks: bool = False
    ) -> tuple[int, int]:
        """Borra versiones y marcadores bajo `prefix` cuya clave cumpla `keep`.

        Devuelve `(borrados, con_error)`. Pagina el listado y borra en lotes de 1000.
        """
        deleted = 0
        failed = 0
        key_marker: str | None = None
        version_marker: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if key_marker is not None:
                kwargs["KeyMarker"] = key_marker
            if version_marker is not None:
                kwargs["VersionIdMarker"] = version_marker
            page = s3.list_object_versions(**kwargs)
            matched = [
                e
                for e in (*page.get("Versions", []), *page.get("DeleteMarkers", []))
                if keep(str(e["Key"])) and not (spare_marks and e.get("Size") == 0)
            ]
            entries = [{"Key": e["Key"], "VersionId": e["VersionId"]} for e in matched]
            # Las marcas de sellado (versiones vacías) se borran pero no se cuentan.
            deleted -= sum(1 for e in matched if e.get("Size") == 0)
            for start in range(0, len(entries), 1000):
                batch = entries[start : start + 1000]
                response = s3.delete_objects(
                    Bucket=bucket, Delete={"Objects": batch, "Quiet": True}
                )
                errors = response.get("Errors", [])
                failed += len(errors)
                deleted += len(batch) - len(errors)
            if not page.get("IsTruncated"):
                break
            key_marker = page.get("NextKeyMarker")
            version_marker = page.get("NextVersionIdMarker")
        return deleted, failed

    def delete_prefix(self, tenant_id: TenantId, prefix: str) -> int:
        """Borra bajo un prefijo del tenant **todas las versiones y marcadores de borrado**.

        Recorre los dos depósitos (documentos y biometría; uno solo si son el mismo). Un
        prefijo con un segmento ``..`` o ``.`` se rechaza; uno vacío equivale a
        ``tenants/<t>/``, nunca a la raíz del depósito. Si queda algún error de borrado
        lanza `OnboardingError`: no devuelve un conteo parcial. Devuelve cuántas
        versiones y marcadores se eliminaron.
        """
        if any(part in {"..", "."} for part in prefix.replace("\\", "/").split("/")):
            raise tenant_scope_error(
                "el prefijo no puede salir del alcance del tenant", tenant_id=tenant_id.value
            )
        scoped = self._scoped(tenant_id, prefix)
        # El prefijo es un directorio: `a/b` no alcanza a `a/bc`.
        if not scoped.endswith("/"):
            scoped += "/"
        tenant_root = f"tenants/{tenant_id.value}/"
        if not scoped.startswith(tenant_root):  # defensa en profundidad
            raise tenant_scope_error(
                "el prefijo no puede salir del alcance del tenant", tenant_id=tenant_id.value
            )
        s3 = client("s3", self._settings.region)
        deleted = 0
        failed = 0
        for bucket in self._all_buckets():
            done, errors = self._purge_versions(
                s3, bucket, scoped, lambda candidate: candidate.startswith(tenant_root)
            )
            deleted += done
            failed += errors
        if failed:
            raise OnboardingError(
                "no se pudieron borrar todos los objetos del prefijo",
                tenant_id=tenant_id.value,
                failed=failed,
                deleted=deleted,
            )
        return deleted


class SecretsManagerProvider(SecretsProvider):
    """Secretos en AWS Secrets Manager, con caché en proceso en el llamador."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def get_secret(self, name: str, *, version: str = "latest") -> str:
        kwargs: dict[str, Any] = {"SecretId": name}
        if version != "latest":
            kwargs["VersionId"] = version
        try:
            response = client("secretsmanager", self._settings.region).get_secret_value(**kwargs)
        except Exception as exc:
            raise ConfigurationError(
                "el secreto no existe o no es accesible", secret_name=name
            ) from exc
        return str(response["SecretString"])

    def get_secret_json(self, name: str, *, version: str = "latest") -> Mapping[str, object]:
        import json

        parsed = json.loads(self.get_secret(name, version=version))
        if not isinstance(parsed, dict):
            raise ConfigurationError("el secreto JSON debe ser un objeto", secret_name=name)
        return parsed

    def rotate(self, name: str) -> str:
        response = client("secretsmanager", self._settings.region).rotate_secret(SecretId=name)
        return str(response["VersionId"])


__all__ = [
    "DynamoDbCapabilityRegistry",
    "DynamoDbFlowSpecRepository",
    "DynamoDbIdempotencyStore",
    "DynamoDbMutexLock",
    "DynamoDbSessionRepository",
    "S3ObjectStorage",
    "SecretsManagerProvider",
]
