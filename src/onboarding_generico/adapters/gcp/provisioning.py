"""Plano de control en Firestore (ADR-0020). Lo usa el operador, nunca la API.

Escribe exactamente lo que leen `tenant_config` y `persistence` (configuración, concesiones,
vínculos, catálogo y specs publicadas) y además:

- ``platform_tenants/{tenant_id}``: directorio de inquilinos.
- ``platform_provisioning/revision``: revisión que toda transacción exige e incrementa.
- ``platform_provisioning_changes/{revisión con 10 dígitos}``: registro encadenado, solo de
  agregado.

El mapa `sub`→inquilino (``platform_config/google:clients:<sub>:tenant_id``) lo escribe
Terraform; aquí solo se lee. Las claves de KMS de cada inquilino también las crea Terraform.

Diferencias con el adaptador de AWS:

- **Una sola transacción** por `apply` cuando cabe en `TRANSACTION_LIMIT` escrituras, con el
  catálogo, lo propio de los inquilinos, las specs (que van dentro del documento, sin subida
  previa), el registro y la revisión: un corte no deja nada escrito. Si no cabe, como en AWS,
  las filas del catálogo van antes en lotes (cada uno con su registro y su revisión) y lo demás
  en la transacción final: un corte puede dejar parte del catálogo, y repetir la operación la
  completa. Si la respuesta se pierde después de confirmar, volver a simular muestra lo que
  falte (o nada).
- Todas las lecturas que condicionan la escritura se hacen dentro de la transacción: si otro
  escritor cambia una, Firestore la reejecuta y la revisión ya no coincide.
- El catálogo guarda una fila por combinación, como en AWS
  (`persistence.FirestoreCapabilityRegistry` documenta el esquema).
- Firestore no tiene IAM por documento: a diferencia de AWS, la negación de escritura de
  plataforma para la identidad de la API no puede aplicarse sobre estas colecciones.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from ...config import Settings
from ...domain.enums import Capability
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
    SpecPublication,
    TenantConfigChange,
    TenantRecord,
    TenantRegistration,
)

# Mismo formato de registro y de huella que en AWS; no dependen de ningún SDK.
from ..aws.provisioning import _digest, _materialized, _summary
from ._client import firestore_client, firestore_transactional
from .persistence import (
    FirestoreCapabilityRegistry,
    FirestoreFlowSpecRepository,
    _has_class_name,
)
from .tenant_config import _is_document_id, grant_document, tenant_config_document

#: Escrituras por transacción que se admiten (cota conservadora).
TRANSACTION_LIMIT: Final[int] = 500
_SNAPSHOT_ATTEMPTS: Final[int] = 3

_DIRECTORY = "platform_tenants"
_CONTROL = "platform_provisioning"
_HEAD = "revision"
_CHANGES = "platform_provisioning_changes"
_CLIENT_PREFIX = "google:clients:"
_CLIENT_SUFFIX = ":tenant_id"

#: (`create` o `set`, referencia, datos).
_Write = tuple[str, Any, dict[str, Any]]


class FirestoreProvisioningRepository(ProvisioningRepository):
    __slots__ = ("_catalog", "_settings", "_specs")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._specs = FirestoreFlowSpecRepository(settings)
        self._catalog = FirestoreCapabilityRegistry(settings)

    def _db(self) -> Any:
        return firestore_client(self._settings.gcp_project, self._settings.firestore_database)

    # -- Lectura ------------------------------------------------------------

    def snapshot(self) -> ProvisioningSnapshot:
        db = self._db()
        for _ in range(_SNAPSHOT_ATTEMPTS):
            revision = _head(db)[0]
            snapshot = self._read(db, revision)
            if _head(db)[0] == revision:
                return snapshot
        raise ConcurrencyError("el plano de control cambia mientras se lee: reintente")

    def _read(self, db: Any, revision: int) -> ProvisioningSnapshot:
        registered = {document.id for document in db.collection(_DIRECTORY).stream()}
        clients: dict[str, str] = {}
        for document in db.collection("platform_config").stream():
            name = document.id
            if name.startswith(_CLIENT_PREFIX) and name.endswith(_CLIENT_SUFFIX):
                value = (document.to_dict() or {}).get("value")
                if isinstance(value, str) and value:
                    clients[name[len(_CLIENT_PREFIX) : -len(_CLIENT_SUFFIX)]] = value
        specs = tuple(_materialized(entry) for entry in self._specs.published())
        scopes = {entry.key.split(":", 1)[0] for entry in specs}
        tenants: dict[str, TenantRecord] = {}
        for name in sorted(registered | set(clients.values()) | scopes):
            try:
                tenant_id = TenantId(name)
            except ValidationError:
                # `GLOBAL` y cualquier valor que no puede ser un inquilino.
                continue
            tenants[name] = _tenant(db, tenant_id, name in registered)
        coverage = tuple(
            _row(capability, document.to_dict() or {})
            for capability in Capability
            for document in self._catalog.catalog_rows(capability).stream()
        )
        return ProvisioningSnapshot(
            revision=revision,
            tenants=tenants,
            coverage=coverage,
            specs=specs,
            client_tenants=clients,
            destination=self._destination(),
        )

    def _destination(self) -> str:
        parts = ["gcp", self._settings.gcp_project, self._settings.firestore_database]
        if self._settings.destination_name:
            parts.append(self._settings.destination_name)
        return ":".join(parts)

    def verify_history(self) -> HistoryReport:
        """Recorre todo el registro desde el primer cambio. No escribe.

        Mismo alcance que en AWS: no detecta una reescritura de la cadena entera y la revisión,
        ni el borrado de los últimos registros con la revisión devuelta a una anterior.
        """
        db = self._db()
        revision, head = _head(db)
        records = sorted(
            (document.id, document.to_dict() or {}) for document in db.collection(_CHANGES).stream()
        )
        problems: list[str] = []
        acknowledged: list[str] = []
        previous, expected = "", 1
        for name, stored in records:
            label = f"CHANGE#{name}"
            number = int(name) if len(name) == 10 and name.isascii() and name.isdigit() else 0
            if not _sound(stored) or int(stored.get("revision", 0)) != number:
                problems.append(f"{label}: el contenido no coincide con su hash")
            if "chain_break" in stored:
                reason = json.loads(str(stored["chain_break"])).get("reason", "")
                acknowledged.append(f"{label}: {reason}")
            elif number != expected or stored.get("previous_hash") != previous:
                problems.append(f"{label}: no encadena con el registro anterior")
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

    # -- Escritura ----------------------------------------------------------

    def apply(self, changes: ProvisioningChangeSet, *, expected_revision: int) -> int:
        """En una transacción si cabe; si no, el catálogo en lotes y lo demás al final."""
        coverage: list[ProvisioningChange] = []
        rest: list[ProvisioningChange] = []
        for change in changes.changes:
            if isinstance(change, CoverageChange):
                coverage.append(change)
                continue
            if isinstance(change, GrantChange):
                _require_document_id(change.principal, "principal")
            rest.append(change)
        # Cada cambio es un documento; cada transacción suma el registro y la revisión.
        size = TRANSACTION_LIMIT - 2
        if len(rest) > size:
            raise ValidationError(
                "el cambio no cabe en una sola transacción",
                field="changes",
                max_changes=size,
            )
        db = self._db()
        if len(changes.changes) <= size:
            batches = [list(changes.changes)]
        else:
            batches = [coverage[start : start + size] for start in range(0, len(coverage), size)]
            if rest:
                # Antes de escribir el catálogo: lo demás sigue como al simular.
                for change in rest:
                    self._write_for(db, None, change)
                batches.append(rest)
        revision = expected_revision
        for index, batch in enumerate(batches):
            revision = self._commit(db, changes, batch, revision, first=index == 0)
        return revision

    def _commit(
        self,
        db: Any,
        changes: ProvisioningChangeSet,
        batch: Sequence[ProvisioningChange],
        expected_revision: int,
        *,
        first: bool,
    ) -> int:
        """Escribe un lote con su registro y la revisión, o nada."""

        def _run(tx: Any) -> int:
            # Todas las lecturas antes de cualquier escritura y sin efectos externos: el SDK
            # puede reejecutar esta función.
            revision, previous_hash = _head(db, tx)
            if revision != expected_revision:
                raise ConcurrencyError("la revisión cambió: vuelva a simular")
            following, broken = _check_last_record(db, tx, revision, previous_hash)
            # La ruptura se reconoce en el primer lote; después el registro debe verificar.
            acknowledged = changes.acknowledged_break if first else ""
            if broken is not None and not acknowledged:
                raise IntegrityError(
                    "el registro de cambios vigente no coincide con la revisión: no se escribió "
                    f"nada. Revise con 'verify-chain' quién modificó {_CONTROL} y {_CHANGES}; "
                    "para continuar de todos modos, use --acknowledge-chain-break con el motivo"
                )
            if broken is None and acknowledged:
                raise ValidationError(
                    "no hay ninguna ruptura del registro que reconocer",
                    field="acknowledge_chain_break",
                )
            if not batch:
                return revision
            writes = [self._write_for(db, tx, change) for change in batch]
            record: dict[str, Any] = {
                "revision": following,
                # Declarativo: la identidad real es la de quien ejecuta (Cloud Audit Logs).
                "declared_actor": changes.actor,
                "plan_hash": changes.plan_hash,
                "previous_hash": previous_hash,
                "occurred_at": datetime.now(UTC).isoformat(),
                "changes": json.dumps([_summary(c) for c in batch], sort_keys=True),
            }
            if broken is not None:
                record["chain_break"] = json.dumps(
                    {"reason": acknowledged, **broken}, sort_keys=True
                )
            change_hash = _digest(record)
            writes.append(
                ("create", _record_reference(db, following), {**record, "change_hash": change_hash})
            )
            writes.append(
                (
                    "set",
                    db.collection(_CONTROL).document(_HEAD),
                    {"revision": following, "change_hash": change_hash},
                )
            )
            for kind, reference, data in writes:
                if kind == "create":
                    tx.create(reference, data)
                else:
                    tx.set(reference, data)
            return following

        try:
            return int(firestore_transactional(_run)(db.transaction()))
        except OnboardingError:
            raise
        except Exception as exc:
            # Con contención persistente, o si otro ocupó un documento al confirmar.
            if _has_class_name(exc, "Aborted") or _has_class_name(exc, "AlreadyExists"):
                raise ConcurrencyError("otro cambio se aplicó a la vez: vuelva a simular") from exc
            raise

    def _write_for(self, db: Any, tx: Any, change: ProvisioningChange) -> _Write:
        """Lee el documento, exige que siga como `before` y devuelve la escritura."""
        if isinstance(change, SpecPublication):
            reference = db.collection("flow_specs").document(f"{change.key}--{change.version}")
            _expect(reference.get(transaction=tx).exists, False)
            return (
                "create",
                reference,
                {
                    "key": change.key,
                    "version": change.version,
                    "content_hash": change.content_hash,
                    "document": dict(change.document),
                    "state": "PUBLISHED",
                },
            )
        if isinstance(change, CoverageChange):
            return self._coverage_write(tx, change)
        tenant_id = TenantId(change.tenant_id)
        if isinstance(change, TenantRegistration):
            reference = db.collection(_DIRECTORY).document(tenant_id.value)
            _expect(reference.get(transaction=tx).exists, False)
            return "create", reference, {"tenant_id": tenant_id.value}
        root = db.collection("tenants").document(tenant_id.value)
        if isinstance(change, TenantConfigChange):
            reference = root.collection("meta").document("config")
            _expect(_config(reference.get(transaction=tx), tenant_id), change.before)
            return "set", reference, tenant_config_document(tenant_id, change.after)
        if isinstance(change, GrantChange):
            reference = root.collection("grants").document(change.principal)
            snapshot = reference.get(transaction=tx)
            _expect(_actions(snapshot, tenant_id) if snapshot.exists else None, change.before)
            return "set", reference, grant_document(change.principal, tenant_id, change.after)
        reference = root.collection("capabilities").document(str(change.capability))
        snapshot = reference.get(transaction=tx)
        _expect(_binding(snapshot.to_dict() or {}) if snapshot.exists else None, change.before)
        return (
            "set",
            reference,
            {"primary": change.after.primary, "fallbacks": list(change.after.fallbacks)},
        )

    def _coverage_write(self, tx: Any, change: CoverageChange) -> _Write:
        """Fila nueva, o cambio de `active` en una existente (el resto se conserva)."""
        row = change.after
        reference = self._catalog.catalog_rows(row.capability).document(
            self._catalog.row_id(row.country, row.document_type, row.version, row.provider_id)
        )
        snapshot = reference.get(transaction=tx)
        stored: dict[str, Any] = (snapshot.to_dict() or {}) if snapshot.exists else {}
        _expect(_row(row.capability, stored) if snapshot.exists else None, change.before)
        if snapshot.exists:
            return "set", reference, {**stored, "active": row.active}
        return (
            "create",
            reference,
            {
                "provider_id": row.provider_id,
                "version": row.version,
                "country": row.country,
                "document_type": row.document_type,
                "active": row.active,
                "metadata": {},
            },
        )


def _expect(current: Any, before: Any) -> None:
    if current != before:
        raise ConcurrencyError("un valor cambió desde la simulación: vuelva a simular")


def _require_document_id(value: str, field: str) -> None:
    if not _is_document_id(value):
        raise ValidationError("identificador no válido", field=field)


def _head(db: Any, tx: Any = None) -> tuple[int, str]:
    """Revisión vigente y hash del último cambio."""
    snapshot = db.collection(_CONTROL).document(_HEAD).get(transaction=tx)
    if not snapshot.exists:
        return 0, ""
    data = snapshot.to_dict() or {}
    return int(data["revision"]), str(data["change_hash"])


def _record_reference(db: Any, number: int) -> Any:
    return db.collection(_CHANGES).document(f"{number:010d}")


def _sound(record: Mapping[str, Any]) -> bool:
    """El registro coincide con su propio hash."""
    body = {name: value for name, value in record.items() if name != "change_hash"}
    return record.get("change_hash") == _digest(body)


def _check_last_record(
    db: Any, tx: Any, revision: int, head: str
) -> tuple[int, dict[str, str] | None]:
    """Número del registro siguiente y, si el vigente no verifica, en qué no coincide.

    Lee el registro de la revisión y el hueco que le sigue: el costo no crece con el historial.
    """

    def read(number: int) -> Mapping[str, Any] | None:
        snapshot = _record_reference(db, number).get(transaction=tx)
        return (snapshot.to_dict() or {}) if snapshot.exists else None

    current = read(revision) if revision else None
    found = "" if current is None else str(current.get("change_hash", ""))
    intact = (
        current is not None
        and _sound(current)
        and int(current.get("revision", 0)) == revision
        and found == head
    )
    following = revision + 1
    occupied = read(following)
    if (intact or revision == 0) and occupied is None:
        return following, None
    if intact or revision == 0:
        found = str(occupied.get("change_hash", "")) if occupied else ""
    # Se salta lo añadido por fuera: no se sobrescribe ningún registro.
    while occupied is not None:
        following += 1
        occupied = read(following)
    return following, {"expected_hash": head, "found_hash": found}


def _require_owner(data: Mapping[str, Any], tenant_id: TenantId) -> None:
    if data.get("tenant_id") != tenant_id.value:
        raise TenantIsolationError(
            "el documento leído pertenece a otro inquilino", tenant_id=tenant_id.value
        )


def _config(snapshot: Any, tenant_id: TenantId) -> dict[str, Any] | None:
    if not snapshot.exists:
        return None
    data = snapshot.to_dict() or {}
    _require_owner(data, tenant_id)
    config: dict[str, Any] = json.loads(str(data["config"]))
    return config


def _actions(snapshot: Any, tenant_id: TenantId) -> tuple[str, ...]:
    """Acciones que el documento concede de verdad, con el mismo criterio que al autorizar."""
    data = snapshot.to_dict() or {}
    _require_owner(data, tenant_id)
    actions = data.get("actions")
    if data.get("principal") != snapshot.id or not isinstance(actions, list):
        return ()
    if not all(isinstance(action, str) for action in actions):
        return ()
    return tuple(sorted(actions))


def _binding(data: Mapping[str, Any]) -> ProviderBinding:
    return ProviderBinding(
        str(data.get("primary", "")), tuple(str(f) for f in data.get("fallbacks", []))
    )


def _tenant(db: Any, tenant_id: TenantId, registered: bool) -> TenantRecord:
    root = db.collection("tenants").document(tenant_id.value)
    capabilities = {str(capability) for capability in Capability}
    return TenantRecord(
        tenant_id=tenant_id.value,
        registered=registered,
        config=_config(root.collection("meta").document("config").get(), tenant_id),
        grants={
            document.id: _actions(document, tenant_id)
            for document in root.collection("grants").stream()
        },
        bindings={
            Capability(document.id): _binding(document.to_dict() or {})
            for document in root.collection("capabilities").stream()
            if document.id in capabilities
        },
    )


def _row(capability: Capability, data: Mapping[str, Any]) -> CoverageRow:
    return CoverageRow(
        capability=capability,
        provider_id=str(data["provider_id"]),
        version=str(data["version"]),
        country=str(data["country"]),
        document_type=str(data["document_type"]),
        active=bool(data.get("active", True)),
    )


__all__ = ["TRANSACTION_LIMIT", "FirestoreProvisioningRepository"]
