"""Plano de control en DynamoDB y S3 (ADR-0020). Lo usa el operador, nunca la API.

Además de los ítems de ejecución (`tenant_config`, `persistence`) escribe en `og-{env}-core`:

- ``PLATFORM#TENANTS`` / ``TENANT#<tid>``: directorio de inquilinos.
- ``PLATFORM#PROVISIONING`` / ``REVISION``: revisión que toda transacción exige e incrementa.
- ``PLATFORM#PROVISIONING`` / ``CHANGE#<revisión>``: registro encadenado, solo de agregado.

Solo usa `Query` y `GetItem` con lectura consistente (`Scan` está denegado).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any, Final

from ...config import Settings
from ...domain.enums import Capability
from ...domain.tenancy import PUBLIC_CONFIG_FIELDS
from ...domain.value_objects import TenantId
from ...errors import (
    ConcurrencyError,
    IntegrityError,
    OnboardingError,
    TenantIsolationError,
    ValidationError,
)
from ...ports.provisioning import (
    CoverageChange,
    CoverageRow,
    GrantChange,
    HistoryReport,
    ProviderBinding,
    ProvisioningChange,
    ProvisioningChangeSet,
    ProvisioningRepository,
    ProvisioningSnapshot,
    PublishedSpec,
    SpecPublication,
    TenantConfigChange,
    TenantRecord,
    TenantRegistration,
)
from ._client import client, resource
from .persistence import (
    DynamoDbFlowSpecRepository,
    _cancellation_codes,
    _error_code,
    _pk,
    _typed,
    binding_item,
    catalog_item,
)
from .tenant_config import grant_item, tenant_config_item

#: Operaciones que admite una transacción de DynamoDB.
TRANSACTION_LIMIT: Final[int] = 100
#: Cada transacción lleva además el registro del cambio y la revisión.
_CHANGES_PER_TRANSACTION: Final[int] = TRANSACTION_LIMIT - 2
_SNAPSHOT_ATTEMPTS: Final[int] = 3

_DIRECTORY = "PLATFORM#TENANTS"
_CONTROL = "PLATFORM#PROVISIONING"
_CLIENT_PREFIX = "KEY#cognito/clients/"
_CLIENT_SUFFIX = "/tenant_id"

_Operation = dict[str, Any]


class DynamoDbProvisioningRepository(ProvisioningRepository):
    __slots__ = ("_settings", "_specs")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._specs = DynamoDbFlowSpecRepository(settings)

    # -- Lectura ------------------------------------------------------------

    def snapshot(self) -> ProvisioningSnapshot:
        for _ in range(_SNAPSHOT_ATTEMPTS):
            revision = self._revision()[0]
            snapshot = self._read(revision)
            if self._revision()[0] == revision:
                return snapshot
        raise ConcurrencyError("el plano de control cambia mientras se lee: reintente")

    def _read(self, revision: int) -> ProvisioningSnapshot:
        registered = {
            str(item["SK"]).removeprefix("TENANT#") for item in self._query("core", _DIRECTORY)
        }
        clients = {
            str(item["SK"])[len(_CLIENT_PREFIX) : -len(_CLIENT_SUFFIX)]: str(item["value"])
            for item in self._query("core", "PLATFORM#CONFIG", _CLIENT_PREFIX)
            if str(item["SK"]).endswith(_CLIENT_SUFFIX)
        }
        specs = tuple(_materialized(entry) for entry in self._specs.published())
        scopes = {entry.key.split(":", 1)[0] for entry in specs}
        tenants: dict[str, TenantRecord] = {}
        for name in sorted(registered | set(clients.values()) | scopes):
            try:
                tenant_id = TenantId(name)
            except ValidationError:
                # `GLOBAL` y cualquier valor que no puede ser un inquilino.
                continue
            tenants[name] = self._tenant(tenant_id, name in registered)
        coverage = tuple(
            CoverageRow(
                capability=capability,
                provider_id=str(item["provider_id"]),
                version=str(item["version"]),
                country=str(item["country"]),
                document_type=str(item["document_type"]),
                active=bool(item.get("active", True)),
            )
            for capability in Capability
            for item in self._query("capability-registry", f"CAPABILITY#{capability}")
        )
        return ProvisioningSnapshot(
            revision=revision,
            tenants=tenants,
            coverage=coverage,
            specs=specs,
            client_tenants=clients,
            destination=self._destination(),
        )

    def _tenant(self, tenant_id: TenantId, registered: bool) -> TenantRecord:
        stored = self._item(_pk(tenant_id), "META")
        config = None
        if stored is not None:
            _require_owner(stored, tenant_id)
            config = json.loads(str(stored["config"]))
        grants: dict[str, tuple[str, ...]] = {}
        for item in self._query("core", _pk(tenant_id), "GRANT#"):
            _require_owner(item, tenant_id)
            grants[str(item["principal"])] = _actions(item)
        bindings: dict[Capability, ProviderBinding] = {}
        for item in self._query("core", _pk(tenant_id), "CAP#"):
            _, _, rest = str(item["SK"]).partition("#")
            name, _, version = rest.rpartition("#")
            if version == "1" and name in {str(c) for c in Capability}:
                bindings[Capability(name)] = ProviderBinding(
                    str(item["primary_provider"]), tuple(str(f) for f in item["fallbacks"])
                )
        return TenantRecord(
            tenant_id=tenant_id.value,
            registered=registered,
            config=config,
            grants=grants,
            bindings=bindings,
        )

    def _table(self, component: str) -> Any:
        return resource("dynamodb", self._settings.region).Table(
            self._settings.resource_name(component)
        )

    def _item(self, partition: str, sort: str) -> Mapping[str, Any] | None:
        response = self._table("core").get_item(
            Key={"PK": partition, "SK": sort}, ConsistentRead=True
        )
        item: Mapping[str, Any] | None = response.get("Item")
        return item

    def _query(self, component: str, partition: str, prefix: str = "") -> list[Mapping[str, Any]]:
        condition = "PK = :pk"
        values = {":pk": partition}
        if prefix:
            condition += " AND begins_with(SK, :prefix)"
            values[":prefix"] = prefix
        items: list[Mapping[str, Any]] = []
        kwargs: dict[str, Any] = {
            "KeyConditionExpression": condition,
            "ExpressionAttributeValues": values,
            "ConsistentRead": True,
        }
        while True:
            response = self._table(component).query(**kwargs)
            items.extend(response.get("Items", []))
            start_key = response.get("LastEvaluatedKey")
            if not start_key:
                return items
            kwargs["ExclusiveStartKey"] = start_key

    def _revision(self) -> tuple[int, str]:
        """Revisión vigente y hash del último cambio."""
        item = self._item(_CONTROL, "REVISION")
        if item is None:
            return 0, ""
        return int(item["revision"]), str(item["change_hash"])

    # -- Escritura ----------------------------------------------------------

    def apply(self, changes: ProvisioningChangeSet, *, expected_revision: int) -> int:
        """Specs a S3, filas de catálogo en lotes y una transacción final con lo demás."""
        revision, previous_hash = self._revision()
        if revision != expected_revision:
            raise ConcurrencyError("la revisión cambió: vuelva a simular")
        following, broken = self._check_last_record(revision, previous_hash)
        acknowledged = changes.acknowledged_break
        if broken is not None and not acknowledged:
            raise IntegrityError(
                "el último registro de cambios no coincide con la revisión: no se escribió nada. "
                "Revise con 'verify-chain' quién modificó PLATFORM#PROVISIONING; para continuar "
                "de todos modos, use --acknowledge-chain-break con el motivo"
            )
        if broken is None and acknowledged:
            raise ValidationError(
                "no hay ninguna ruptura del registro que reconocer",
                field="acknowledge_chain_break",
            )
        coverage = [c for c in changes.changes if isinstance(c, CoverageChange)]
        rest = [c for c in changes.changes if not isinstance(c, CoverageChange)]
        # Todo se valida antes de la primera escritura.
        if len(rest) > _CHANGES_PER_TRANSACTION:
            raise ValidationError(
                "el cambio no cabe en una sola transacción",
                field="changes",
                max_changes=_CHANGES_PER_TRANSACTION,
            )
        final: list[tuple[ProvisioningChange, _Operation]] = [
            (change, self._operation(change)) for change in rest
        ]
        for change in rest:
            if isinstance(change, SpecPublication):
                self._specs.upload(change.document)

        size = _CHANGES_PER_TRANSACTION
        batches: list[list[tuple[ProvisioningChange, _Operation]]] = [
            [(change, self._operation(change)) for change in coverage[start : start + size]]
            for start in range(0, len(coverage), size)
        ]
        if final:
            batches.append(final)
        for batch in batches:
            previous_hash = self._commit(
                batch, changes, revision, previous_hash, following=following, broken=broken
            )
            revision, following, broken = following, following + 1, None
        return revision

    def _destination(self) -> str:
        parts = ["aws", self._settings.region, self._settings.resource_name("core")]
        if self._settings.destination_name:
            parts.append(self._settings.destination_name)
        return ":".join(parts)

    def _check_last_record(self, revision: int, head: str) -> tuple[int, dict[str, str] | None]:
        """Número del registro siguiente y, si el último no verifica, en qué no coincide.

        Lee un solo registro, de modo que el costo no crece con el historial. La cadena completa la
        recorre `verify_history`.
        """
        records = self._records(last_only=True)
        if not records:
            if revision == 0:
                return 1, None
            return revision + 1, {"expected_hash": head, "found_hash": ""}
        last = records[0]
        number = _number(last)
        found = str(last.get("change_hash", ""))
        if (
            number == revision
            and _sound(last)
            and int(last.get("revision", 0)) == revision
            and found == head
        ):
            return revision + 1, None
        if self._revision()[0] != revision:
            raise ConcurrencyError("otro cambio se aplicó a la vez: vuelva a simular")
        # El número siguiente salta los registros añadidos por fuera: no se sobrescribe ninguno.
        return max(revision, number) + 1, {"expected_hash": head, "found_hash": found}

    def _records(self, *, last_only: bool = False) -> list[Mapping[str, Any]]:
        if not last_only:
            return self._query("core", _CONTROL, "CHANGE#")
        response = self._table("core").query(
            KeyConditionExpression="PK = :pk AND begins_with(SK, :prefix)",
            ExpressionAttributeValues={":pk": _CONTROL, ":prefix": "CHANGE#"},
            ScanIndexForward=False,
            Limit=1,
            ConsistentRead=True,
        )
        return list(response.get("Items", []))

    def verify_history(self) -> HistoryReport:
        """Recorre todo el registro desde el primer cambio. No escribe.

        Detecta un registro alterado, borrado o añadido por fuera. No detecta que alguien con
        permiso de escritura reescriba la cadena entera y la revisión, ni que borre los últimos
        registros y devuelva el ítem de revisión a uno anterior.
        """
        revision, head = self._revision()
        records = self._records()
        problems: list[str] = []
        acknowledged: list[str] = []
        previous, expected = "", 1
        for stored in records:
            sort_key = str(stored.get("SK", ""))
            number = _number(stored)
            if not _sound(stored) or int(stored.get("revision", 0)) != number:
                problems.append(f"{sort_key}: el contenido no coincide con su hash")
            if "chain_break" in stored:
                reason = json.loads(str(stored["chain_break"])).get("reason", "")
                acknowledged.append(f"{sort_key}: {reason}")
            elif number != expected or stored.get("previous_hash") != previous:
                problems.append(f"{sort_key}: no encadena con el registro anterior")
            previous, expected = str(stored.get("change_hash", "")), number + 1
        if revision != expected - 1 or head != previous:
            problems.append("el ítem de revisión no coincide con el último registro")
        return HistoryReport(
            destination=self._destination(),
            revision=revision,
            records=len(records),
            acknowledged=tuple(acknowledged),
            problems=tuple(problems),
        )

    def _commit(
        self,
        batch: Sequence[tuple[ProvisioningChange, _Operation]],
        changes: ProvisioningChangeSet,
        revision: int,
        previous_hash: str,
        *,
        following: int,
        broken: Mapping[str, str] | None,
    ) -> str:
        record: dict[str, Any] = {
            "PK": _CONTROL,
            "SK": f"CHANGE#{following:010d}",
            "revision": following,
            # Declarativo: la identidad real es la del rol que ejecuta (CloudTrail).
            "declared_actor": changes.actor,
            "plan_hash": changes.plan_hash,
            "previous_hash": previous_hash,
            "occurred_at": datetime.now(UTC).isoformat(),
            "changes": json.dumps([_summary(change) for change, _ in batch], sort_keys=True),
        }
        if broken is not None:
            record["chain_break"] = json.dumps(
                {"reason": changes.acknowledged_break, **broken}, sort_keys=True
            )
        change_hash = _digest(record)
        guard: dict[str, Any] = (
            {"ConditionExpression": "attribute_not_exists(SK)"}
            if revision == 0
            else _equals({"revision": revision})
        )
        operations = [operation for _, operation in batch]
        operations.append(self._put("core", {**record, "change_hash": change_hash}, _absent()))
        operations.append(
            self._put(
                "core",
                {
                    "PK": _CONTROL,
                    "SK": "REVISION",
                    "revision": following,
                    "change_hash": change_hash,
                },
                guard,
            )
        )
        try:
            client("dynamodb", self._settings.region).transact_write_items(TransactItems=operations)
        except Exception as exc:
            code = _error_code(exc)
            if code == "TransactionConflictException" or (
                code == "TransactionCanceledException"
                and {"ConditionalCheckFailed", "TransactionConflict"}
                & set(_cancellation_codes(exc))
            ):
                raise ConcurrencyError("otro cambio se aplicó a la vez: vuelva a simular") from exc
            raise
        return change_hash

    def _put(
        self, component: str, item: Mapping[str, Any], condition: Mapping[str, Any]
    ) -> _Operation:
        return {
            "Put": {
                "TableName": self._settings.resource_name(component),
                "Item": _typed(item),
                **_typed_values(condition),
            }
        }

    def _operation(self, change: ProvisioningChange) -> _Operation:
        """Operación condicionada a que el valor guardado siga siendo el de `before`."""
        if isinstance(change, CoverageChange):
            return self._coverage_operation(change)
        if isinstance(change, SpecPublication):
            from ...composer.spec import FlowSpec

            header = self._specs.header_item(FlowSpec.parse(change.document))
            return self._put("core", header, _absent())
        tenant_id = TenantId(change.tenant_id)
        if isinstance(change, TenantRegistration):
            entry = {"PK": _DIRECTORY, "SK": f"TENANT#{tenant_id.value}"}
            return self._put("core", {**entry, "tenant_id": tenant_id.value}, _absent())
        if isinstance(change, TenantConfigChange):
            item = tenant_config_item(tenant_id, change.after)
            condition = self._unchanged(
                item, change.before, lambda s: json.loads(str(s["config"])), ("config",)
            )
        elif isinstance(change, GrantChange):
            item = grant_item(change.principal, tenant_id, change.after)
            condition = self._unchanged(item, change.before, _actions, ("actions",))
        else:
            item = binding_item(
                tenant_id, change.capability, change.after.primary, change.after.fallbacks
            )
            condition = self._unchanged(
                item,
                change.before,
                lambda s: ProviderBinding(str(s["primary_provider"]), tuple(s["fallbacks"])),
                ("primary_provider", "fallbacks"),
            )
        return self._put("core", item, condition)

    def _unchanged(
        self,
        item: Mapping[str, Any],
        before: Any,
        read: Callable[[Mapping[str, Any]], Any],
        attributes: Sequence[str],
    ) -> Mapping[str, Any]:
        """Compara lo guardado con `before` y condiciona la escritura a ese valor exacto."""
        stored = self._item(str(item["PK"]), str(item["SK"]))
        if (None if stored is None else read(stored)) != before:
            raise ConcurrencyError("un valor cambió desde la simulación: vuelva a simular")
        if stored is None:
            return _absent()
        return _equals({name: stored[name] for name in attributes})

    def _coverage_operation(self, change: CoverageChange) -> _Operation:
        row = change.after
        item = catalog_item(
            row.capability,
            row.provider_id,
            row.version,
            country=row.country,
            document_type=row.document_type,
            active=row.active,
        )
        if change.before is None:
            return self._put("capability-registry", item, _absent())
        # Solo cambia `active`: el resto de la fila (sus metadatos) se conserva.
        return {
            "Update": {
                "TableName": self._settings.resource_name("capability-registry"),
                "Key": _typed({"PK": item["PK"], "SK": item["SK"]}),
                "UpdateExpression": "SET #n = :n",
                "ConditionExpression": "#n = :o",
                "ExpressionAttributeNames": {"#n": "active"},
                "ExpressionAttributeValues": _typed({":n": row.active, ":o": change.before.active}),
            }
        }


def _digest(record: Mapping[str, Any]) -> str:
    """Hash de un registro de cambio sin su propio `change_hash`."""
    encoded = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _number(record: Mapping[str, Any]) -> int:
    """Número de un `CHANGE#`; 0 si la clave no tiene esa forma."""
    sort_key = str(record.get("SK", ""))
    number = sort_key.removeprefix("CHANGE#")
    well_formed = len(number) == 10 and number.isascii() and number.isdigit()
    return int(number) if well_formed else 0


def _sound(record: Mapping[str, Any]) -> bool:
    """El registro coincide con su propio hash."""
    body = {name: value for name, value in record.items() if name != "change_hash"}
    body["revision"] = int(body.get("revision", 0))
    return record.get("change_hash") == _digest(body)


def _absent() -> dict[str, Any]:
    return {"ConditionExpression": "attribute_not_exists(SK)"}


def _equals(expected: Mapping[str, Any]) -> dict[str, Any]:
    names = list(expected)
    return {
        "ConditionExpression": " AND ".join(f"#a{i} = :a{i}" for i in range(len(names))),
        "ExpressionAttributeNames": {f"#a{i}": name for i, name in enumerate(names)},
        "ExpressionAttributeValues": {f":a{i}": expected[name] for i, name in enumerate(names)},
    }


def _typed_values(condition: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(condition)
    if "ExpressionAttributeValues" in out:
        out["ExpressionAttributeValues"] = _typed(out["ExpressionAttributeValues"])
    return out


def _actions(item: Mapping[str, Any]) -> tuple[str, ...]:
    # Un ítem mal formado no concede nada, igual que al autorizar.
    actions = item.get("actions")
    if not isinstance(actions, (list, set, frozenset)):
        return ()
    return tuple(sorted(str(action) for action in actions))


def _require_owner(item: Mapping[str, Any], tenant_id: TenantId) -> None:
    if item.get("tenant_id") != tenant_id.value:
        raise TenantIsolationError(
            "el ítem leído pertenece a otro inquilino", tenant_id=tenant_id.value
        )


def _materialized(entry: PublishedSpec) -> PublishedSpec:
    """Lee el documento una sola vez; un fallo de la spec se repite en cada lectura."""
    try:
        document = entry.load()
    except (OnboardingError, ValueError, KeyError, TypeError, AttributeError) as exc:
        failure = exc

        def load() -> Mapping[str, Any]:
            raise failure.with_traceback(None)

    else:

        def load() -> Mapping[str, Any]:
            return document

    return PublishedSpec(entry.key, entry.version, entry.resolution, load)


def _summary(change: ProvisioningChange) -> dict[str, Any]:
    """Lo que queda en el registro: identidades, versiones y valores; nunca el documento."""
    if isinstance(change, SpecPublication):
        return {
            "type": type(change).__name__,
            "key": change.key,
            "version": change.version,
            "content_hash": change.content_hash,
        }
    if isinstance(change, TenantConfigChange):
        before = change.before or {}
        differing = sorted(
            name
            for name in set(before) | set(change.after)
            if before.get(name) != change.after.get(name)
        )
        public = [name for name in differing if name in PUBLIC_CONFIG_FIELDS]
        return {
            "type": type(change).__name__,
            "tenant_id": change.tenant_id,
            # De lo que no es un campo conocido queda solo el nombre.
            "fields": differing,
            "before": {name: before.get(name) for name in public},
            "after": {name: change.after.get(name) for name in public},
        }
    return {"type": type(change).__name__, **asdict(change)}


__all__ = ["TRANSACTION_LIMIT", "DynamoDbProvisioningRepository"]
