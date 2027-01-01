"""Casos de uso: alta y suspensión de un inquilino y publicación de un flujo global.

Planificar lee una foto, calcula los cambios, simula la foto resultante y compara la resolución
de todos los inquilinos (ADR-0020). No escribe. Aplicar exige confirmar la huella del plan y la
revisión de la foto con la que se calculó.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass, replace
from typing import Any

from ..composer.registry import GLOBAL_TENANT, parse_semver
from ..composer.spec import FlowSpec, compact_spec_json
from ..composer.validator import CapabilityCatalog, FlowSpecValidator
from ..domain.enums import Capability, DecisionIssuer, DocumentType
from ..domain.retention import RetentionPolicy
from ..domain.tenancy import (
    DEFAULT_TENANT_CONFIG,
    DELEGATION_PROHIBITED_JURISDICTIONS,
    KNOWN_TIERS,
    PURGE_ACTIONS,
    PURGE_PRINCIPAL,
    REQUESTER_ACTIONS,
    REVIEWER_ACTIONS,
    merge_tenant_config,
    prohibits_delegation,
)
from ..domain.value_objects import TenantId
from ..errors import (
    ConcurrencyError,
    ConfigurationError,
    DomainError,
    OnboardingError,
    ValidationError,
)
from ..ports.provisioning import (
    BindingChange,
    CoverageChange,
    CoverageRow,
    GrantChange,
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
from .provisioning_impact import (
    Impact,
    OutcomeKind,
    ResolutionKey,
    compare,
    evaluate,
    key_space,
)

#: Prefijo de los avisos sobre quién conserva acceso.
ACCESS_WARNING = "ATENCIÓN: "
#: Prefijo de los incumplimientos de la regla de Bolivia que ya existían antes del plan.
DELEGATION_WARNING = "ATENCIÓN Bolivia: "
_MAX_REASON = 500
_RETENTION_SOURCES = frozenset({"jurisdiction", "tenant", "flow"})
_RETENTION_RANGES = {
    "min_years": (0, 100),
    "session_ttl_seconds": (300, 86_400),
    "kyc_file_retention_days": (1, 36_500),
    "biometric_retention_days": (0, 36_500),
}
_PROVIDER_TOKEN = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_COUNTRY = re.compile(r"[A-Z]{2}|\*")
_DOCUMENT_TYPES = frozenset(str(member) for member in DocumentType) | {"*"}


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    """Proveedor pedido para una capacidad; el orden de la lista es el de la cadena."""

    capability: Capability
    provider_id: str
    version: str
    countries: tuple[str, ...]
    document_types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OnboardingCommand:
    tenant_id: str
    requester_client: str
    reviewer_client: str
    config: Mapping[str, Any] = field(default_factory=dict)
    providers: tuple[ProviderRequest, ...] = ()
    spec_document: Mapping[str, Any] | None = None
    reactivate: bool = False
    reactivate_provider: bool = False
    allow_dual_role: bool = False
    overwrite: bool = False
    #: Quita las concesiones de principales que no figuran en el pedido.
    revoke_unlisted: bool = False
    replace_bindings: frozenset[Capability] = frozenset()


@dataclass(frozen=True, slots=True)
class ProvisioningPlan:
    """Lo que se escribiría y su efecto sobre todos los inquilinos."""

    revision: int
    changes: tuple[ProvisioningChange, ...]
    impacts: tuple[Impact, ...]
    blockers: tuple[str, ...]
    notes: tuple[str, ...]
    effective_thresholds: Mapping[str, float]
    plan_hash: str
    #: Nube, región y tabla o proyecto sobre los que se calculó.
    destination: str = ""

    @property
    def accepted(self) -> bool:
        return not self.blockers


def parse_providers(raw: Any) -> tuple[ProviderRequest, ...]:
    """Lee la lista `providers` del documento de alta."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValidationError("'providers' debe ser una lista", field="providers")
    result: list[ProviderRequest] = []
    for index, item in enumerate(raw):
        where = f"providers[{index}]"
        if not isinstance(item, Mapping):
            raise ValidationError(f"{where} debe ser un objeto", field=where)
        unknown = set(item) - {
            "capability",
            "provider_id",
            "version",
            "countries",
            "document_types",
        }
        if unknown:
            raise ValidationError(f"{where} tiene campos desconocidos", field=where)
        try:
            capability = Capability(str(item.get("capability")))
        except ValueError as exc:
            raise ValidationError(f"{where}: capacidad desconocida", field=where) from exc
        result.append(
            ProviderRequest(
                capability=capability,
                provider_id=_token(item.get("provider_id"), f"{where}.provider_id"),
                version=_token(item.get("version", "1.0.0"), f"{where}.version"),
                countries=_values(item.get("countries"), _COUNTRY.fullmatch, f"{where}.countries"),
                document_types=_values(
                    item.get("document_types", ["*"]),
                    _DOCUMENT_TYPES.__contains__,
                    f"{where}.document_types",
                ),
            )
        )
    return tuple(result)


def _token(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _PROVIDER_TOKEN.fullmatch(value):
        raise ValidationError(f"{where} no es un identificador válido", field=where)
    return value


def _values(raw: Any, valid: Any, where: str) -> tuple[str, ...]:
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(value, str) and valid(value) for value in raw)
    ):
        raise ValidationError(
            f"{where} debe ser una lista no vacía de valores válidos", field=where
        )
    return tuple(dict.fromkeys(raw))


class PlanTenantOnboarding:
    """Planifica el alta de un inquilino. No escribe."""

    __slots__ = ("_repository",)

    def __init__(self, repository: ProvisioningRepository) -> None:
        self._repository = repository

    def execute(self, command: OnboardingCommand) -> ProvisioningPlan:
        tenant_id = TenantId(command.tenant_id).value
        _check_config_input(command.config)
        _check_single_version(command.providers)
        requested = {p.capability for p in command.providers}
        if command.replace_bindings - requested:
            raise ValidationError(
                "solo se reemplaza el vínculo de una capacidad pedida", field="replace_bindings"
            )

        snapshot = self._repository.snapshot()
        record = snapshot.tenants.get(tenant_id) or TenantRecord(tenant_id)
        blockers: list[str] = []
        notes: list[str] = []
        changes: list[ProvisioningChange] = []

        _check_clients(command, tenant_id, snapshot, blockers)
        config = _plan_config(command, record, snapshot.revision, changes, blockers, notes)
        _check_retention_period(config)
        if not record.registered:
            changes.append(TenantRegistration(tenant_id))
        _plan_grants(command, record, changes, blockers, notes)
        _plan_coverage(command, snapshot, changes, blockers, notes)
        _plan_bindings(command, record, changes, notes)
        spec = self._plan_spec(command, tenant_id, snapshot, changes, blockers, notes)

        after = _project(snapshot, changes)
        impacts = compare(snapshot, after)
        blockers.extend(_blocking_reasons(impacts))
        _check_delegation(snapshot, after, blockers, notes, onboarded=tenant_id)
        _check_partial_delegation(snapshot, changes, blockers)
        if spec is not None:
            blockers.extend(_requested_keys_blockers(spec, tenant_id, after))
        return _plan(snapshot, changes, impacts, blockers, notes, config["thresholds"])

    @staticmethod
    def _plan_spec(
        command: OnboardingCommand,
        tenant_id: str,
        snapshot: ProvisioningSnapshot,
        changes: list[ProvisioningChange],
        blockers: list[str],
        notes: list[str],
    ) -> FlowSpec | None:
        if command.spec_document is None:
            return None
        document = copy.deepcopy(dict(command.spec_document))
        scope = _scope_of(document)
        if scope == GLOBAL_TENANT:
            document["metadata"] = {**document["metadata"], "tenant": tenant_id}
            notes.append(f"la especificación cambia de ámbito: {GLOBAL_TENANT} -> {tenant_id}")
        elif scope != tenant_id:
            raise ValidationError(
                "la especificación pertenece a otro inquilino", field="metadata.tenant"
            )
        return _plan_publication(document, snapshot, changes, blockers, notes)


class PlanTenantSuspension:
    """Planifica la suspensión de un inquilino. No escribe.

    `suspension_id` identifica esta suspensión con la revisión leída, sin marca de hora: el
    plan se recalcula al aplicar y su huella debe ser la misma. Una baja pedida durante una
    suspensión anterior queda anulada (ADR-0024).
    """

    __slots__ = ("_repository",)

    def __init__(self, repository: ProvisioningRepository) -> None:
        self._repository = repository

    def execute(
        self,
        tenant_id: str,
        *,
        requester_client: str,
        reviewer_client: str,
        allow_dual_role: bool = False,
    ) -> ProvisioningPlan:
        command = OnboardingCommand(
            tenant_id=TenantId(tenant_id).value,
            requester_client=requester_client,
            reviewer_client=reviewer_client,
            allow_dual_role=allow_dual_role,
        )
        snapshot = self._repository.snapshot()
        record = snapshot.tenants.get(command.tenant_id)
        blockers: list[str] = []
        notes: list[str] = []
        changes: list[ProvisioningChange] = []
        _check_clients(command, command.tenant_id, snapshot, blockers)
        stored = record.config if record is not None else None
        if stored is None:
            blockers.append("el inquilino no existe: no hay nada que suspender")
        elif stored.get("active", True) is False and stored.get("suspension_id"):
            # Renovarlo anularía una baja ya pedida.
            notes.append("el inquilino ya está suspendido")
        else:
            config = {**stored, "active": False, "suspension_id": _suspension_id(snapshot.revision)}
            changes.append(TenantConfigChange(command.tenant_id, stored, config))
        impacts = compare(snapshot, _project(snapshot, changes))
        blockers.extend(_blocking_reasons(impacts))
        return _plan(snapshot, changes, impacts, blockers, notes, {})


class PlanGlobalPublication:
    """Planifica la publicación de una especificación `GLOBAL`. No escribe."""

    __slots__ = ("_repository",)

    def __init__(self, repository: ProvisioningRepository) -> None:
        self._repository = repository

    def execute(self, document: Mapping[str, Any]) -> ProvisioningPlan:
        if _scope_of(document) != GLOBAL_TENANT:
            raise ValidationError(
                "solo se publica aquí una especificación GLOBAL", field="metadata.tenant"
            )
        snapshot = self._repository.snapshot()
        blockers: list[str] = []
        notes: list[str] = []
        changes: list[ProvisioningChange] = []
        _plan_publication(copy.deepcopy(dict(document)), snapshot, changes, blockers, notes)
        after = _project(snapshot, changes)
        impacts = compare(snapshot, after)
        blockers.extend(_blocking_reasons(impacts))
        _check_delegation(snapshot, after, blockers, notes)
        return _plan(snapshot, changes, impacts, blockers, notes, {})


class ApplyProvisioningPlan:
    """Escribe un plan recién recalculado, solo si su huella es la confirmada."""

    __slots__ = ("_repository",)

    def __init__(self, repository: ProvisioningRepository) -> None:
        self._repository = repository

    def execute(
        self,
        plan: ProvisioningPlan,
        *,
        confirmed_hash: str,
        actor: str,
        acknowledge_chain_break: str | None = None,
    ) -> int:
        if not actor.strip():
            raise ValidationError("falta quién aplica el cambio", field="actor")
        reason = (acknowledge_chain_break or "").strip()
        if acknowledge_chain_break is not None and not 0 < len(reason) <= _MAX_REASON:
            raise ValidationError(
                f"el motivo exige entre 1 y {_MAX_REASON} caracteres",
                field="acknowledge_chain_break",
            )
        if confirmed_hash != plan.plan_hash:
            raise ConcurrencyError("la huella no coincide con el plan actual: vuelva a simular")
        if not plan.accepted:
            raise DomainError("el plan está bloqueado y no se aplica")
        if not plan.changes:
            if reason:
                # Sin registro nuevo, el motivo no quedaría escrito en ninguna parte.
                raise ValidationError(
                    "el plan no tiene cambios: la ruptura no quedaría registrada",
                    field="acknowledge_chain_break",
                )
            return plan.revision
        return self._repository.apply(
            ProvisioningChangeSet(
                actor=actor,
                plan_hash=plan.plan_hash,
                changes=plan.changes,
                acknowledged_break=reason,
            ),
            expected_revision=plan.revision,
        )


# -- Pasos del plan -------------------------------------------------------------


def _check_config_input(config: Mapping[str, Any]) -> None:
    unknown = set(config) - {
        "jurisdiction",
        "decision_issuer",
        "thresholds",
        "retention",
        "tier",
    }
    if unknown:
        raise ValidationError(
            f"campos de configuración no admitidos: {', '.join(sorted(unknown))}", field="config"
        )
    # Un nulo explícito se guardaría y la ejecución fallaría al leerlo.
    empty = sorted(name for name, value in config.items() if value is None)
    if empty:
        raise ValidationError(
            f"la configuración no admite nulos: {', '.join(empty)}", field=f"config.{empty[0]}"
        )
    tier = config.get("tier", "standard")
    if not isinstance(tier, str) or tier.lower() not in KNOWN_TIERS:
        raise ValidationError("plan del inquilino desconocido", field="config.tier")
    issuer = config.get("decision_issuer", str(DecisionIssuer.SIGNALS_ONLY))
    if not isinstance(issuer, str) or issuer not in {str(member) for member in DecisionIssuer}:
        raise ValidationError("emisor del veredicto desconocido", field="config.decision_issuer")
    jurisdiction = config.get("jurisdiction", "MX")
    if not (isinstance(jurisdiction, str) and re.fullmatch(r"[A-Z]{2}", jurisdiction)):
        raise ValidationError("jurisdicción inválida", field="config.jurisdiction")
    thresholds = config.get("thresholds", {})
    if not isinstance(thresholds, Mapping) or not set(thresholds) <= set(
        DEFAULT_TENANT_CONFIG["thresholds"]
    ):
        raise ValidationError("hay umbrales con nombre desconocido", field="config.thresholds")
    if not isinstance(thresholds.get("require_mrz", True), bool):
        raise ValidationError(
            "'require_mrz' debe ser verdadero o falso", field="config.thresholds"
        )
    # `NaN` e infinito no cumplen el intervalo.
    if not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1
        for name, v in thresholds.items()
        if name != "require_mrz"
    ):
        raise ValidationError(
            "los umbrales deben ser números entre 0 y 1", field="config.thresholds"
        )
    _check_retention(config.get("retention", {}))


def _check_retention_period(config: Mapping[str, Any]) -> None:
    """Rechaza un alta cuya jurisdicción no tenga plazo de país ni plazo propio."""
    try:
        RetentionPolicy.from_config(config)
    except ConfigurationError as exc:
        field = f"config.{exc.details.get('field', 'retention')}"
        raise ValidationError(exc.message, field=field) from exc


def _check_retention(retention: Any) -> None:
    """Lista cerrada: la retención queda íntegra en el registro y no puede llevar texto libre."""
    if not isinstance(retention, Mapping):
        raise ValidationError("'retention' debe ser un objeto", field="config.retention")
    for name, value in retention.items():
        if name == "inherits_from":
            valid = isinstance(value, str) and value in _RETENTION_SOURCES
        elif name == "regulated_entity":
            # La excepción solo la fija quien opera el alta: la API no escribe configuración.
            valid = isinstance(value, bool)
        elif name in _RETENTION_RANGES:
            low, high = _RETENTION_RANGES[name]
            valid = isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
        else:
            # Sin repetir la clave: podría ser el dato que se quiere dejar fuera.
            raise ValidationError(
                "'retention' trae un campo desconocido; se admiten "
                f"{', '.join(['inherits_from', 'regulated_entity', *_RETENTION_RANGES])}",
                field="config.retention",
            )
        if not valid:
            raise ValidationError(f"valor inválido en 'retention.{name}'", field="config.retention")


def _check_single_version(providers: Sequence[ProviderRequest]) -> None:
    versions: dict[tuple[Capability, str], str] = {}
    for request in providers:
        identity = (request.capability, request.provider_id)
        if versions.setdefault(identity, request.version) != request.version:
            raise ValidationError(
                f"el pedido trae dos versiones de {request.provider_id} para {request.capability}",
                field="providers",
            )


def _check_clients(
    command: OnboardingCommand,
    tenant_id: str,
    snapshot: ProvisioningSnapshot,
    blockers: list[str],
) -> None:
    for role, client in (
        ("solicitante", command.requester_client),
        ("revisor", command.reviewer_client),
    ):
        owner = snapshot.client_tenants.get(client)
        if owner is None:
            blockers.append(f"el cliente {role} no figura en el mapa cliente-inquilino")
        elif owner != tenant_id:
            blockers.append(f"el cliente {role} pertenece a otro inquilino")
    if command.requester_client == command.reviewer_client and not command.allow_dual_role:
        blockers.append("solicitante y revisor son el mismo cliente (exige --allow-dual-role)")


def _suspension_id(revision: int) -> str:
    return f"r{revision}"


def _plan_config(
    command: OnboardingCommand,
    record: TenantRecord,
    revision: int,
    changes: list[ProvisioningChange],
    blockers: list[str],
    notes: list[str],
) -> dict[str, Any]:
    stored = record.config
    was_active = stored is None or stored.get("active", True) is True
    config = merge_tenant_config(stored or {}, command.config)
    config["active"] = was_active or command.reactivate
    if config["active"]:
        config.pop("suspension_id", None)
    else:
        # Un alta sobre un suspendido renueva la suspensión y anula una baja ya pedida.
        if "suspension_id" in config:
            config["suspension_id"] = _suspension_id(revision)
        notes.append("el inquilino sigue suspendido (reactivarlo exige --reactivate)")
    if stored is None:
        changes.append(TenantConfigChange(record.tenant_id, None, config))
        return config
    if config != dict(stored):
        differing = sorted(
            name
            for name in set(config) | set(stored)
            # La suspensión la administra el alta: no exige --overwrite.
            if name != "suspension_id" and config.get(name) != stored.get(name)
        )
        if command.reactivate and not was_active:
            differing = [name for name in differing if name != "active"]
        if differing and not command.overwrite:
            blockers.append(
                f"la configuración guardada difiere en {', '.join(differing)} (exige --overwrite)"
            )
        changes.append(TenantConfigChange(record.tenant_id, stored, config))
    return config


def _plan_grants(
    command: OnboardingCommand,
    record: TenantRecord,
    changes: list[ProvisioningChange],
    blockers: list[str],
    notes: list[str],
) -> None:
    desired: dict[str, frozenset[str]] = {command.requester_client: REQUESTER_ACTIONS}
    desired[command.reviewer_client] = (
        desired.get(command.reviewer_client, frozenset()) | REVIEWER_ACTIONS
    )
    desired[PURGE_PRINCIPAL] = PURGE_ACTIONS
    for principal, actions in desired.items():
        stored = record.grants.get(principal)
        if stored is not None and set(stored) == actions:
            continue
        # Una concesión vacía (revocada) no da nada: volver a concederla no reemplaza nada.
        if stored and not command.overwrite:
            blockers.append(
                f"'{principal}' ya tiene otras concesiones (reemplazarlas exige --overwrite)"
            )
        changes.append(GrantChange(record.tenant_id, principal, stored, tuple(sorted(actions))))
    for principal, held in sorted(record.grants.items()):
        if principal in desired or not held:
            continue
        if command.revoke_unlisted:
            # No se borra el ítem: queda sin acciones, que no concede nada.
            changes.append(GrantChange(record.tenant_id, principal, held, ()))
        else:
            notes.append(
                f"{ACCESS_WARNING}'{principal}' no figura en el pedido y conserva "
                f"{', '.join(sorted(held))} (quitarlo exige --revoke-unlisted)"
            )


def _plan_coverage(
    command: OnboardingCommand,
    snapshot: ProvisioningSnapshot,
    changes: list[ProvisioningChange],
    blockers: list[str],
    notes: list[str],
) -> None:
    existing: dict[tuple[Capability, str, str, str], list[CoverageRow]] = {}
    inactive: set[tuple[Capability, str]] = set()
    for row in snapshot.coverage:
        identity = (row.capability, row.provider_id, row.country, row.document_type)
        existing.setdefault(identity, []).append(row)
        if not row.active:
            inactive.add((row.capability, row.provider_id))
    planned: set[tuple[Capability, str, str, str]] = set()
    for request in command.providers:
        provider = (request.capability, request.provider_id)
        keep_inactive = provider in inactive and not command.reactivate_provider
        if keep_inactive:
            notes.append(
                f"{request.provider_id} está inactivo para {request.capability}: "
                "sigue así (reactivarlo exige --reactivate-provider)"
            )
        for country in request.countries:
            for document_type in request.document_types:
                identity = (*provider, country, document_type)
                if identity in planned:
                    continue
                planned.add(identity)
                found = existing.get(identity)
                if not found:
                    changes.append(
                        CoverageChange(
                            None,
                            CoverageRow(
                                request.capability,
                                request.provider_id,
                                request.version,
                                country,
                                document_type,
                                not keep_inactive,
                            ),
                        )
                    )
                    continue
                same = [row for row in found if row.version == request.version]
                if not same:
                    blockers.append(
                        f"{request.provider_id} ya figura en el catálogo para {request.capability} "
                        f"({country}, {document_type}) con otra versión"
                    )
                elif not same[0].active and command.reactivate_provider:
                    changes.append(CoverageChange(same[0], replace(same[0], active=True)))


def _plan_bindings(
    command: OnboardingCommand,
    record: TenantRecord,
    changes: list[ProvisioningChange],
    notes: list[str],
) -> None:
    requested: dict[Capability, dict[str, None]] = {}
    for request in command.providers:
        requested.setdefault(request.capability, {})[request.provider_id] = None
    for capability, providers in requested.items():
        chain = tuple(providers)
        stored = record.bindings.get(capability)
        if stored is not None and capability not in command.replace_bindings:
            appended = tuple(p for p in chain if p not in stored.chain)
            if tuple(p for p in stored.chain if p in chain) != tuple(
                p for p in chain if p in stored.chain
            ):
                notes.append(
                    f"{capability}: se conserva el orden guardado "
                    "(reordenar exige --replace-binding)"
                )
            chain = (*stored.chain, *appended)
        binding = ProviderBinding(chain[0], chain[1:])
        if binding != stored:
            changes.append(BindingChange(record.tenant_id, capability, stored, binding))


def _scope_of(document: Mapping[str, Any]) -> str:
    metadata = document.get("metadata")
    if not isinstance(metadata, Mapping):
        raise ValidationError("la especificación no tiene 'metadata'", field="metadata")
    return str(metadata.get("tenant", GLOBAL_TENANT))


def _plan_publication(
    document: Mapping[str, Any],
    snapshot: ProvisioningSnapshot,
    changes: list[ProvisioningChange],
    blockers: list[str],
    notes: list[str],
) -> FlowSpec:
    spec = FlowSpec.parse(document)
    report = FlowSpecValidator(CapabilityCatalog()).validate(spec)
    blockers.extend(f"especificación inválida: {issue}" for issue in report.errors)
    limit = snapshot.max_spec_bytes
    if limit is not None and len(compact_spec_json(document).encode("utf-8")) > limit:
        blockers.append(f"la especificación supera los {limit} bytes que admite el destino")
    published = next(
        (e for e in snapshot.specs if (e.key, e.version) == (spec.key, spec.version)), None
    )
    if published is None:
        changes.append(SpecPublication(spec.key, spec.version, spec.content_hash, document))
    elif _published_hash(published) != spec.content_hash:
        blockers.append(
            f"{spec.key} {spec.version} ya está publicada con otro contenido (suba la versión)"
        )
    else:
        notes.append(f"{spec.key} {spec.version} ya estaba publicada")
    newer = [
        entry.version
        for entry in snapshot.specs
        if entry.key == spec.key and parse_semver(entry.version) > parse_semver(spec.version)
    ]
    if newer:
        notes.append(
            f"{spec.key} {spec.version} queda inerte: ya está publicada la "
            f"{max(newer, key=parse_semver)}, que es la que se resuelve"
        )
    return spec


def _published_hash(entry: PublishedSpec) -> str:
    try:
        return FlowSpec.parse(entry.load()).content_hash
    except (OnboardingError, ValueError, KeyError, TypeError, AttributeError):
        return ""


def _check_delegation(
    before: ProvisioningSnapshot,
    after: ProvisioningSnapshot,
    blockers: list[str],
    notes: list[str],
    onboarded: str = "",
) -> None:
    """Art. 32(II) del Instructivo UIF: en Bolivia la Debida Diligencia no se delega.

    Bloquea lo que el plan introduce o empeora: un inquilino `MIDDLEWARE` que gana una clave
    ejecutable en Bolivia (porque cambia el flujo, el catálogo o su emisor, o porque se reactiva).
    Lo que ya estaba así antes del plan se avisa sin bloquear solo si el pedido no toca a ese
    inquilino: el alta de `onboarded` no se acepta mientras lo deje en esa situación.
    """
    delegating = [name for name, record in sorted(after.tenants.items()) if _delegates(record)]
    if not delegating:
        return
    tiers = sorted({key.tier for key in key_space(before, after)})
    keys = [
        ResolutionKey(country, str(document_type), tier)
        for country in sorted(DELEGATION_PROHIBITED_JURISDICTIONS)
        for document_type in DocumentType
        for tier in tiers
    ]
    new = evaluate(after, keys=keys, tenants=delegating)
    old = evaluate(before, keys=keys, tenants=delegating)
    for name in delegating:
        previous = before.tenants.get(name)
        config = after.tenants[name].config or {}
        # Reactivar vuelve a poner en marcha sesiones que hoy no existen.
        existed = (
            previous is not None
            and _delegates(previous)
            and (_is_active(previous) or not _is_active(after.tenants[name]))
        )
        executable = {key for key in keys if new[name, key].kind is OutcomeKind.EXECUTABLE}
        already = {key for key in keys if existed and old[name, key].kind is OutcomeKind.EXECUTABLE}
        declared = prohibits_delegation(config.get("jurisdiction"))
        if executable - already or (name == onboarded and (executable or declared)):
            blockers.append(f"Bolivia no admite 'MIDDLEWARE' como emisor del veredicto: {name}")
        elif executable or declared:
            # Un inquilino ajeno al pedido: no lo bloquea, pero queda a la vista.
            notes.append(
                f"{DELEGATION_WARNING}'{name}' ya tenía 'MIDDLEWARE' como emisor del veredicto "
                "en Bolivia; este plan no lo introduce ni lo empeora y hay que corregirlo"
            )


def _check_partial_delegation(
    snapshot: ProvisioningSnapshot,
    changes: Sequence[ProvisioningChange],
    blockers: list[str],
) -> None:
    """La misma regla sobre lo que puede dejar un corte: el catálogo nuevo y nada más.

    El catálogo se escribe antes que la transacción con la configuración, los vínculos y las
    especificaciones. Como sus filas solo amplían lo ejecutable, basta juzgarlo completo.
    """
    coverage = [change for change in changes if isinstance(change, CoverageChange)]
    if not coverage:
        return
    found: list[str] = []
    _check_delegation(snapshot, _project(snapshot, coverage), found, [])
    blockers.extend(
        f"{reason} (si la aplicación se corta tras escribir el catálogo; cambie antes el "
        "emisor en una operación aparte, sin proveedores)"
        for reason in found
    )


def _delegates(record: TenantRecord) -> bool:
    return (record.config or {}).get("decision_issuer") == DecisionIssuer.MIDDLEWARE.value


def _is_active(record: TenantRecord) -> bool:
    return record.config is not None and record.config.get("active", True) is True


def _blocking_reasons(impacts: Sequence[Impact]) -> list[str]:
    return [
        f"{impact.tenant_id} {impact.key.country}/{impact.key.document_type}/{impact.key.tier}: "
        f"{impact.reason}"
        for impact in impacts
        if impact.blocking
    ]


def _requested_keys_blockers(
    spec: FlowSpec, tenant_id: str, after: ProvisioningSnapshot
) -> list[str]:
    """Toda clave que declara la spec pedida tiene que ser ejecutable para su inquilino.

    Una spec que no coincide con ninguna clave evaluada tampoco sirve a nadie: bloquea.
    """
    keys = [
        key
        for key in key_space(after)
        if spec.resolution.matches(
            country=key.country, document_type=key.document_type, tier=key.tier
        )
    ]
    if not keys:
        return ["la especificación pedida no es ejecutable en ninguna clave"]
    result = evaluate(after, keys=keys, tenants=[tenant_id])
    reasons: list[str] = []
    for key in keys:
        outcome = result[tenant_id, key]
        if outcome.kind is not OutcomeKind.EXECUTABLE:
            detail = ", ".join(outcome.missing) or outcome.code
            reasons.append(
                f"la especificación pedida no es ejecutable en "
                f"{key.country}/{key.document_type}/{key.tier}: {outcome.kind} {detail}".rstrip()
            )
    return reasons


def _project(
    snapshot: ProvisioningSnapshot, changes: Sequence[ProvisioningChange]
) -> ProvisioningSnapshot:
    """La foto tal como quedaría con los cambios aplicados."""
    tenants = dict(snapshot.tenants)
    coverage = {
        (r.capability, r.provider_id, r.country, r.document_type, r.version): r
        for r in snapshot.coverage
    }
    specs = list(snapshot.specs)
    for change in changes:
        if isinstance(change, CoverageChange):
            row = change.after
            identity = (
                row.capability,
                row.provider_id,
                row.country,
                row.document_type,
                row.version,
            )
            coverage[identity] = row
        elif isinstance(change, SpecPublication):
            specs.append(_as_published(change))
        else:
            record = tenants.get(change.tenant_id) or TenantRecord(change.tenant_id)
            if isinstance(change, TenantRegistration):
                record = replace(record, registered=True)
            elif isinstance(change, TenantConfigChange):
                record = replace(record, config=change.after)
            elif isinstance(change, GrantChange):
                record = replace(record, grants={**record.grants, change.principal: change.after})
            else:
                record = replace(
                    record, bindings={**record.bindings, change.capability: change.after}
                )
            tenants[change.tenant_id] = record
    return replace(snapshot, tenants=tenants, coverage=tuple(coverage.values()), specs=tuple(specs))


def _as_published(change: SpecPublication) -> PublishedSpec:
    resolution = FlowSpec.parse(change.document).resolution
    return PublishedSpec(
        key=change.key,
        version=change.version,
        resolution={
            "countries": list(resolution.countries),
            "document_types": list(resolution.document_types),
            "tiers": list(resolution.tiers),
        },
        load=lambda: change.document,
    )


# -- Huella ---------------------------------------------------------------------


def _canonical(value: Any) -> Any:
    if is_dataclass(value) and not isinstance(value, type):
        body = {f.name: _canonical(getattr(value, f.name)) for f in fields(value)}
        return {"type": type(value).__name__, **body}
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_canonical(v) for v in value)
    return value


def _plan(
    snapshot: ProvisioningSnapshot,
    changes: Sequence[ProvisioningChange],
    impacts: tuple[Impact, ...],
    blockers: Sequence[str],
    notes: Sequence[str],
    thresholds: Mapping[str, float],
) -> ProvisioningPlan:
    registered = {c.tenant_id for c in changes if isinstance(c, TenantRegistration)}
    unlisted = [
        f"{name} tiene configuración pero no figura en el directorio; se evalúa igual"
        for name, record in sorted(snapshot.tenants.items())
        if record.config is not None and not record.registered and name not in registered
    ]
    body = {
        "destination": snapshot.destination,
        "revision": snapshot.revision,
        "changes": _canonical(list(changes)),
        "impacts": _canonical(list(impacts)),
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return ProvisioningPlan(
        revision=snapshot.revision,
        changes=tuple(changes),
        impacts=impacts,
        blockers=tuple(dict.fromkeys(blockers)),
        notes=tuple(dict.fromkeys([*notes, *unlisted])),
        effective_thresholds=dict(thresholds),
        plan_hash=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        destination=snapshot.destination,
    )


__all__ = [
    "ACCESS_WARNING",
    "DELEGATION_WARNING",
    "ApplyProvisioningPlan",
    "OnboardingCommand",
    "PlanGlobalPublication",
    "PlanTenantOnboarding",
    "PlanTenantSuspension",
    "ProviderRequest",
    "ProvisioningPlan",
    "parse_providers",
]
