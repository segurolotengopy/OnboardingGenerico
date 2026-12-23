"""Efecto de un cambio de plataforma sobre lo que cada inquilino puede resolver.

Función pura sobre fotos del plano de control: para cada inquilino y cada clave (país,
documento, nivel) repite lo que hace `StartSession` (resolver la spec, comprobar proveedor por
paso y validar) y compara antes y después. Solo bloquea lo que empeora.
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass

from ..composer.registry import FlowSpecRegistry
from ..composer.spec import FlowSpec
from ..composer.spec_loading import load_published_specs
from ..composer.validator import CapabilityCatalog, FlowSpecValidator
from ..domain.enums import Capability, DocumentType
from ..errors import AmbiguousFlowSpecError, NoApplicableFlowSpecError, OnboardingError
from ..ports.provisioning import CoverageRow, ProvisioningSnapshot, TenantRecord

#: Representantes de «cualquier otro»: ningún dato del catálogo ni de una spec los nombra.
UNNAMED_COUNTRY = "??"
UNNAMED_TIER = "(otro)"


class OutcomeKind(enum.StrEnum):
    EXECUTABLE = "EXECUTABLE"
    NO_FLOW = "NO_FLOW"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_PROVISIONED = "NOT_PROVISIONED"
    BROKEN = "BROKEN"


@dataclass(frozen=True, slots=True, order=True)
class ResolutionKey:
    country: str
    document_type: str
    tier: str


@dataclass(frozen=True, slots=True)
class Outcome:
    """Qué pasa al pedir una sesión con una clave."""

    kind: OutcomeKind
    spec_key: str = ""
    spec_version: str = ""
    #: (capacidad, cadena de `proveedor@versión`) en el orden de los pasos.
    chains: tuple[tuple[str, tuple[str, ...]], ...] = ()
    missing: tuple[str, ...] = ()
    code: str = ""


@dataclass(frozen=True, slots=True)
class Impact:
    tenant_id: str
    key: ResolutionKey
    before: Outcome
    after: Outcome
    blocking: bool
    reason: str


Evaluation = dict[tuple[str, ResolutionKey], Outcome]


def key_space(*snapshots: ProvisioningSnapshot) -> tuple[ResolutionKey, ...]:
    """Países y niveles nombrados en specs o catálogo, más uno sin nombrar; todo documento."""
    countries = {UNNAMED_COUNTRY}
    tiers = {UNNAMED_TIER}
    for snapshot in snapshots:
        countries.update(row.country for row in snapshot.coverage)
        registry = _registry(snapshot)
        for spec in registry.specs:
            countries.update(spec.resolution.countries)
            tiers.update(spec.resolution.tiers)
        for entry in snapshot.specs:
            raw = entry.resolution
            if isinstance(raw, dict):
                countries.update(str(value) for value in raw.get("countries", ()))
                tiers.update(str(value) for value in raw.get("tiers", ()))
    countries.discard("*")
    tiers.discard("*")
    return tuple(
        ResolutionKey(country, str(document_type), tier)
        for country in sorted(countries)
        for document_type in DocumentType
        for tier in sorted(tiers)
    )


def evaluate(
    snapshot: ProvisioningSnapshot,
    *,
    keys: Sequence[ResolutionKey] | None = None,
    tenants: Sequence[str] | None = None,
) -> Evaluation:
    """Resultado de cada clave para cada inquilino de la foto (o de `tenants`)."""
    resolved_keys = key_space(snapshot) if keys is None else keys
    registry = _registry(snapshot)
    validator = FlowSpecValidator(CapabilityCatalog())
    invalid: dict[tuple[str, str], str] = {}
    result: Evaluation = {}
    for tenant_id in sorted(snapshot.tenants) if tenants is None else tenants:
        record = snapshot.tenants.get(tenant_id) or TenantRecord(tenant_id)
        for key in resolved_keys:
            result[tenant_id, key] = _outcome(
                snapshot.coverage, record, key, registry, validator, invalid
            )
    return result


def compare(before: ProvisioningSnapshot, after: ProvisioningSnapshot) -> tuple[Impact, ...]:
    """Cambios de resolución entre dos fotos, más los fallos previos que siguen igual."""
    keys = key_space(before, after)
    tenants = sorted(set(before.tenants) | set(after.tenants))
    old = evaluate(before, keys=keys, tenants=tenants)
    new = evaluate(after, keys=keys, tenants=tenants)
    impacts: list[Impact] = []
    for tenant_id in tenants:
        record = after.tenants.get(tenant_id)
        suspended = (
            record is None or record.config is None or record.config.get("active", True) is not True
        )
        for key in keys:
            previous, current = old[tenant_id, key], new[tenant_id, key]
            if previous == current:
                if current.kind in {OutcomeKind.AMBIGUOUS, OutcomeKind.BROKEN}:
                    impacts.append(
                        Impact(
                            tenant_id, key, previous, current, False, "fallo anterior sin cambios"
                        )
                    )
                continue
            worsening = _worsening(previous, current)
            reason = worsening or "cambia sin empeorar"
            if worsening and suspended:
                reason = f"{worsening} (inquilino suspendido o sin configuración)"
            impacts.append(
                Impact(tenant_id, key, previous, current, bool(worsening) and not suspended, reason)
            )
    return tuple(impacts)


def _worsening(before: Outcome, after: Outcome) -> str:
    """Motivo por el que `after` es peor que `before`; vacío si no lo es."""
    if before.kind is OutcomeKind.EXECUTABLE:
        return "" if after.kind is OutcomeKind.EXECUTABLE else "deja de ser ejecutable"
    if after.kind is OutcomeKind.AMBIGUOUS and before.kind is not OutcomeKind.AMBIGUOUS:
        return "ambigüedad nueva"
    if (
        before.kind is OutcomeKind.NOT_PROVISIONED
        and after.kind is OutcomeKind.NOT_PROVISIONED
        and set(after.missing) - set(before.missing)
    ):
        return "faltan capacidades adicionales"
    return ""


def _registry(snapshot: ProvisioningSnapshot) -> FlowSpecRegistry:
    # El orden importa (de dos specs ambiguas se omite la segunda): es el del almacén.
    return load_published_specs(sorted(snapshot.specs, key=lambda e: f"{e.key}/{e.version}/"))


def _outcome(
    coverage: Sequence[CoverageRow],
    record: TenantRecord,
    key: ResolutionKey,
    registry: FlowSpecRegistry,
    validator: FlowSpecValidator,
    invalid: dict[tuple[str, str], str],
) -> Outcome:
    try:
        spec = registry.resolve(
            tenant_id=record.tenant_id,
            country=key.country,
            document_type=key.document_type,
            tier=key.tier,
        ).spec
    except NoApplicableFlowSpecError:
        return Outcome(OutcomeKind.NO_FLOW)
    except AmbiguousFlowSpecError as exc:
        return Outcome(OutcomeKind.AMBIGUOUS, code=exc.code)
    except (OnboardingError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return Outcome(OutcomeKind.BROKEN, code=getattr(exc, "code", type(exc).__name__))

    chains: list[tuple[str, tuple[str, ...]]] = []
    missing: set[str] = set()
    for step in spec.steps:
        capability = step.capability.capability
        chain = provider_chain(coverage, record, capability, key)
        if chain:
            chains.append((str(capability), chain))
        else:
            missing.add(str(capability))
    if missing:
        return Outcome(
            OutcomeKind.NOT_PROVISIONED,
            spec_key=spec.key,
            spec_version=spec.version,
            missing=tuple(sorted(missing)),
        )
    code = _validation_code(spec, validator, invalid)
    if code:
        return Outcome(OutcomeKind.BROKEN, spec_key=spec.key, spec_version=spec.version, code=code)
    return Outcome(
        OutcomeKind.EXECUTABLE,
        spec_key=spec.key,
        spec_version=spec.version,
        chains=tuple(chains),
    )


def _validation_code(
    spec: FlowSpec, validator: FlowSpecValidator, cache: dict[tuple[str, str], str]
) -> str:
    identity = (spec.key, spec.version)
    if identity not in cache:
        try:
            validator.validate(spec).raise_if_failed()
            cache[identity] = ""
        except OnboardingError as exc:
            cache[identity] = exc.code
    return cache[identity]


def provider_chain(
    coverage: Sequence[CoverageRow],
    record: TenantRecord,
    capability: Capability,
    key: ResolutionKey,
) -> tuple[str, ...]:
    """Misma regla que `resolve_provider`: la cadena del vínculo filtrada por el catálogo."""
    binding = record.bindings.get(capability)
    if binding is None:
        return ()
    covering: dict[str, str] = {}
    for row in sorted(coverage, key=lambda r: (r.country, r.document_type, r.version)):
        if (
            row.capability is capability
            and row.active
            and row.country in {key.country, "*"}
            and row.document_type in {key.document_type, "*"}
        ):
            covering[row.provider_id] = row.version
    return tuple(f"{p}@{covering[p]}" for p in binding.chain if p in covering)


__all__ = [
    "UNNAMED_COUNTRY",
    "UNNAMED_TIER",
    "Evaluation",
    "Impact",
    "Outcome",
    "OutcomeKind",
    "ResolutionKey",
    "compare",
    "evaluate",
    "key_space",
    "provider_chain",
]
