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

- **Una sola transacción** por `apply`, con el catálogo, lo propio de los inquilinos, las specs
  (que van dentro del documento, sin subida previa), el registro y la revisión. Un corte no deja
  nada escrito; si la respuesta se pierde después de confirmar, volver a simular muestra lo que
  falte (o nada). AWS escribe el catálogo en lotes aparte.
- Todas las lecturas que condicionan la escritura se hacen dentro de la transacción: si otro
  escritor cambia una, Firestore la reejecuta y la revisión ya no coincide.
- Un cambio que no cabe en `TRANSACTION_LIMIT` escrituras se rechaza antes de escribir.
- **Catálogo:** hay un documento por capacidad y proveedor, con listas de países y de tipos de
  documento, una sola versión y una sola marca `active`; el lector concede su producto. Si las
  filas pedidas no se pueden expresar así sin conceder de más (o mezclan versiones o estados),
  no se escribe nada. AWS guarda una fila por combinación y sí admite esos casos.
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
from .persistence import FirestoreFlowSpecRepository, _has_class_name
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
    __slots__ = ("_settings", "_specs")

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._specs = FirestoreFlowSpecRepository(settings)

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
            row
            for capability in Capability
            for document in _providers(db, capability).stream()
            for row in _rows(capability, document.id, document.to_dict() or {}).values()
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
        """Todo el conjunto, con su registro y la revisión, en una sola transacción."""
        coverage: dict[tuple[Capability, str], list[CoverageChange]] = {}
        rest: list[ProvisioningChange] = []
        for change in changes.changes:
            if isinstance(change, CoverageChange):
                _require_document_id(change.after.provider_id, "providers")
                key = (change.after.capability, change.after.provider_id)
                coverage.setdefault(key, []).append(change)
            else:
                if isinstance(change, GrantChange):
                    _require_document_id(change.principal, "principal")
                rest.append(change)
        # Cada cambio propio y cada proveedor es un documento; más el registro y la revisión.
        if len(rest) + len(coverage) + 2 > TRANSACTION_LIMIT:
            raise ValidationError(
                "el cambio no cabe en una sola transacción",
                field="changes",
                max_changes=TRANSACTION_LIMIT - 2,
            )
        db = self._db()

        def _run(tx: Any) -> int:
            # Todas las lecturas antes de cualquier escritura y sin efectos externos: el SDK
            # puede reejecutar esta función.
            revision, previous_hash = _head(db, tx)
            if revision != expected_revision:
                raise ConcurrencyError("la revisión cambió: vuelva a simular")
            following, broken = _check_last_record(db, tx, revision, previous_hash)
            acknowledged = changes.acknowledged_break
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
            if not changes.changes:
                return revision
            writes = [self._write_for(db, tx, change) for change in rest]
            writes += [
                _coverage_write(db, tx, capability, provider_id, rows)
                for (capability, provider_id), rows in coverage.items()
            ]
            record: dict[str, Any] = {
                "revision": following,
                # Declarativo: la identidad real es la de quien ejecuta (Cloud Audit Logs).
                "declared_actor": changes.actor,
                "plan_hash": changes.plan_hash,
                "previous_hash": previous_hash,
                "occurred_at": datetime.now(UTC).isoformat(),
                "changes": json.dumps([_summary(c) for c in changes.changes], sort_keys=True),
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
        if isinstance(change, CoverageChange):  # pragma: no cover - se escribe aparte
            raise ValidationError("el catálogo se escribe por proveedor", field="changes")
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


def _providers(db: Any, capability: Capability) -> Any:
    return db.collection("catalog").document(str(capability)).collection("providers")


def _rows(
    capability: Capability, provider_id: str, data: Mapping[str, Any]
) -> dict[tuple[str, str], CoverageRow]:
    """Filas que concede un documento del catálogo: países por tipos de documento."""
    version = str(data.get("version", "unknown"))
    active = data.get("active") is True
    return {
        (str(country), str(document_type)): CoverageRow(
            capability, provider_id, version, str(country), str(document_type), active
        )
        for country in data.get("countries", [])
        for document_type in data.get("document_types", [])
    }


def _coverage_write(
    db: Any,
    tx: Any,
    capability: Capability,
    provider_id: str,
    changes: Sequence[CoverageChange],
) -> _Write:
    """Combina las filas pedidas con el documento del proveedor, sin conceder de más."""
    reference = _providers(db, capability).document(provider_id)
    snapshot = reference.get(transaction=tx)
    stored: dict[str, Any] = (snapshot.to_dict() or {}) if snapshot.exists else {}
    current = _rows(capability, provider_id, stored)
    rows = dict(current)
    for change in changes:
        row = change.after
        found = current.get((row.country, row.document_type))
        if found is not None and found.version != row.version:
            found = None
        _expect(found, change.before)
        rows[row.country, row.document_type] = row
    countries = list(
        dict.fromkeys([*stored.get("countries", []), *(c.after.country for c in changes)])
    )
    document_types = list(
        dict.fromkeys(
            [*stored.get("document_types", []), *(c.after.document_type for c in changes)]
        )
    )
    versions = {row.version for row in rows.values()}
    versions.update(change.after.version for change in changes)
    if snapshot.exists:
        versions.add(str(stored.get("version", "unknown")))
    states = {row.active for row in rows.values()}
    # `*` cubre cualquier valor: cada par que se va a conceder tiene que estar pedido.
    exact = all(
        any((c, d) in rows for c in (country, "*") for d in (document_type, "*"))
        for country in countries
        for document_type in document_types
    )
    if len(versions) != 1 or len(states) != 1 or not exact:
        raise ValidationError(
            f"el catálogo de Google no puede expresar esas filas de {provider_id} para "
            f"{capability} sin conceder de más: cada proveedor admite una sola versión, un solo "
            "estado y todos sus países con todos sus tipos de documento. No se escribió nada",
            field="providers",
        )
    data = {
        "metadata": {},
        **stored,
        "version": versions.pop(),
        "countries": countries,
        "document_types": document_types,
        "active": states.pop(),
    }
    return "set", reference, data


__all__ = ["TRANSACTION_LIMIT", "FirestoreProvisioningRepository"]
