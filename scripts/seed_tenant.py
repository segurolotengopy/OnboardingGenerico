#!/usr/bin/env python3
"""Alta idempotente de un inquilino en AWS.

Deja, mediante los adaptadores del propio paquete, los ítems que el código lee: catálogo de
capacidades y vínculos del inquilino (derivados de la especificación), permisos de los
clientes de servicio y del servicio de purga, especificación de flujo publicada y
configuración del inquilino. La configuración se escribe al final, así que un inquilino nuevo
no queda activo con el alta a medias. Un alta cortada se completa repitiéndola.

La especificación se publica en el alcance del inquilino. `--global-spec` la publica para
todos; antes, el script comprueba con el resolvedor del paquete que ningún inquilino quede
con una resolución ambigua o inejecutable.

Sin `--apply` no escribe nada: solo lee y muestra lo que haría. Lo que ya existe y es
distinto no se pisa sin `--overwrite`. Reactivar un inquilino suspendido exige
`--reactivate` y reactivar un proveedor, `--reactivate-provider`. Una versión publicada de
una especificación no se reemplaza nunca. El catálogo solo crece: no se borran filas.

No crea claves ni llama a KMS: la clave del inquilino la crea la aplicación en el primer uso.

No escribe el vínculo cliente de Cognito → inquilino (`PLATFORM#CONFIG`): lo escribe
Terraform, que es quien crea los clientes.

Uso:
    python scripts/seed_tenant.py --env dev --region REGION --specs-bucket DEPOSITO \\
        --tenant-id acme --jurisdiction MX --tier standard \\
        --client-id ID_DEL_CLIENTE --spec flujo.json [--apply]
"""

from __future__ import annotations

import argparse
import dataclasses
import itertools
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onboarding_generico.adapters.aws._client import resource
from onboarding_generico.adapters.aws.persistence import (
    DynamoDbCapabilityRegistry,
    DynamoDbFlowSpecRepository,
    _pk,
)
from onboarding_generico.adapters.aws.spec_registry import load_flow_spec_registry
from onboarding_generico.adapters.aws.tenant_config import (
    DEDICATED_TIERS,
    DynamoDbAuthorizationProvider,
    DynamoDbConfigProvider,
    require_known_tier,
)
from onboarding_generico.adapters.inmemory.security import (
    DEFAULT_TENANT_CONFIG,
    InMemoryAuthorizationProvider,
    InMemoryConfigProvider,
)
from onboarding_generico.composer.registry import GLOBAL_TENANT, FlowSpecRegistry
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.validator import (
    CapabilityCatalog,
    FlowSpecValidator,
)
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.enums import Capability, DecisionIssuer
from onboarding_generico.domain.value_objects import ProviderRef, TenantId
from onboarding_generico.errors import (
    ConfigurationError,
    NoApplicableFlowSpecError,
    OnboardingError,
)

#: Principal con el que la purga y el vencimiento se autorizan (`PurgeCommand.principal`).
PURGE_PRINCIPAL = "svc-gdpr"
PURGE_ACTIONS = frozenset({"tenant:purge"})
REQUESTER_ACTIONS = frozenset(
    {"session:create", "session:read", "session:submit_artifact", "session:decide"}
)
REVIEWER_ACTIONS = frozenset({"review:read", "review:resolve"})

PROVIDER_VERSION = "1.0.0"

_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_+.-]{1,128}$")

CREATE = "crear"
EXTEND = "ampliar"
REACTIVATE = "reactivar"
SAME = "sin cambios"
DIFFERS = "difiere"
BLOCKED = "bloqueado"

#: Valores que ninguna especificación nombra: representan a los que solo cubre un `*`.
_ANY = ("ZZ", "OTRO_DOCUMENTO", "OTRO_NIVEL")

_Row = dict[str, Any]


@dataclass(frozen=True)
class Request:
    tenant_id: TenantId
    jurisdiction: str
    tier: str
    decision_issuer: str
    clients: tuple[str, ...]
    reviewers: tuple[str, ...]
    spec_document: Mapping[str, Any]
    global_spec: bool = False
    #: Inquilinos ya dados de alta, además de los de `OG_TENANT_IDS`.
    existing_tenants: tuple[str, ...] = ()
    reactivate: bool = False
    reactivate_providers: tuple[str, ...] = ()
    allow_dual_role: bool = False


@dataclass(frozen=True)
class Change:
    status: str
    item: str
    write: Callable[[], object] | None = None
    note: str = ""


class _AdditiveCatalog(DynamoDbCapabilityRegistry):
    """Catálogo en el que `register_provider` solo agrega.

    El adaptador borra, después de escribir, las filas del proveedor que no se le pasaron.
    Esta variante no le muestra ninguna a esa limpieza, así que no borra nada.
    """

    __slots__ = ()

    def _catalog_items(self, capability: Capability) -> list[Mapping[str, Any]]:
        return []


class _SimulatedCatalog(DynamoDbCapabilityRegistry):
    """Catálogo tal como quedaría: las filas actuales más las que se van a escribir."""

    __slots__ = ("_planned",)

    def __init__(self, settings: Settings, planned: Mapping[Capability, list[_Row]]) -> None:
        super().__init__(settings)
        self._planned = planned

    def _catalog_items(self, capability: Capability) -> list[Mapping[str, Any]]:
        planned = self._planned.get(capability, [])
        replaced = {(r["provider_id"], r["country"], r["document_type"]) for r in planned}
        current = [
            r
            for r in super()._catalog_items(capability)
            if (r["provider_id"], r["country"], r["document_type"]) not in replaced
        ]
        return [*current, *planned]


def _tenant_config(request: Request) -> dict[str, Any]:
    return {
        "active": True,
        "jurisdiction": request.jurisdiction,
        "tier": request.tier,
        "decision_issuer": request.decision_issuer,
    }


def scoped_document(request: Request) -> dict[str, Any]:
    """El documento con el alcance en que se publica: el inquilino, salvo `--global-spec`."""
    document = dict(request.spec_document)
    scope = GLOBAL_TENANT if request.global_spec else request.tenant_id.value
    document["metadata"] = {**document["metadata"], "tenant": scope}
    return document


def validate(request: Request) -> FlowSpec:
    """Comprueba todo antes de leer o escribir en AWS. Devuelve la spec ya validada."""
    tenant = request.tenant_id
    require_known_tier(tenant, {"tier": request.tier})
    if not re.fullmatch(r"[A-Z]{2}", request.jurisdiction):
        raise ConfigurationError("la jurisdicción es un código de país de dos mayúsculas")
    DecisionIssuer(request.decision_issuer)
    # La regla de jurisdicción y emisor es la del propio paquete.
    local = InMemoryConfigProvider()
    local.register_tenant(tenant, _tenant_config(request))
    local.get_decision_issuer(tenant)

    if not request.clients:
        raise ConfigurationError("falta al menos un cliente de servicio")
    for client_id in (*request.clients, *request.reviewers):
        if not _CLIENT_ID_RE.fullmatch(client_id) or client_id == PURGE_PRINCIPAL:
            raise ConfigurationError("identificador de cliente no admitido")
    if set(request.clients) & set(request.reviewers) and not request.allow_dual_role:
        raise ConfigurationError(
            "un cliente no puede ser solicitante y revisor a la vez (separación de funciones); "
            "si es deliberado, use --allow-dual-role"
        )
    for other in request.existing_tenants:
        TenantId(other)

    original = FlowSpec.parse(request.spec_document)
    if original.tenant not in {GLOBAL_TENANT, tenant.value}:
        raise ConfigurationError("la especificación pertenece a otro inquilino")
    spec = FlowSpec.parse(scoped_document(request))
    FlowSpecValidator(CapabilityCatalog()).validate(spec).raise_if_failed()
    if any(not step.provider for step in spec.steps):
        raise ConfigurationError("cada paso de la especificación debe declarar su proveedor")
    return spec


def _chains(spec: FlowSpec) -> dict[Capability, tuple[str, ...]]:
    """Cadena de proveedores por capacidad, en el orden en que la spec los declara."""
    chains: dict[Capability, tuple[str, ...]] = {}
    for step in spec.steps:
        capability = step.capability.capability
        chains[capability] = tuple(
            dict.fromkeys((*chains.get(capability, ()), *step.provider_chain))
        )
    return chains


def _catalog_changes(
    settings: Settings, request: Request, spec: FlowSpec
) -> tuple[list[Change], dict[Capability, list[_Row]]]:
    """Un cambio por proveedor, con las filas que faltan. No borra ni pisa las existentes."""
    registry = DynamoDbCapabilityRegistry(settings)
    additive = _AdditiveCatalog(settings)
    changes: list[Change] = []
    planned: dict[Capability, list[_Row]] = {}
    for capability, chain in _chains(spec).items():
        # Lectura de filas completas: el puerto solo devuelve identificadores.
        rows = sorted(registry._catalog_items(capability), key=lambda r: str(r["SK"]))
        for provider_id in chain:
            item = f"catálogo {capability} / {provider_id}"
            own = [r for r in rows if r["provider_id"] == provider_id]
            version = str(own[-1]["version"]) if own else PROVIDER_VERSION
            missing: list[_Row] = []
            inactive: dict[str, Mapping[str, Any]] = {}
            for country in spec.resolution.countries:
                for document_type in spec.resolution.document_types:
                    covering = [
                        r
                        for r in own
                        if r["country"] in {country, "*"}
                        and r["document_type"] in {document_type, "*"}
                    ]
                    if not covering:
                        missing.append(
                            {
                                "provider_id": provider_id,
                                "version": version,
                                "country": country,
                                "document_type": document_type,
                                "active": True,
                                "metadata": {},
                            }
                        )
                    elif not any(r.get("active", True) for r in covering):
                        inactive.update({str(r["SK"]): r for r in covering})
            if not missing and not inactive:
                changes.append(Change(SAME, item))
                continue
            # Ampliar un proveedor desactivado por completo también lo reactivaría.
            deactivated = bool(own) and not any(r.get("active", True) for r in own)
            if (inactive or deactivated) and provider_id not in request.reactivate_providers:
                note = f"inactivo; para reactivarlo use --reactivate-provider {provider_id}"
                changes.append(Change(BLOCKED, item, note=note))
                continue
            new_rows = [*missing, *({**r, "active": True} for r in inactive.values())]
            planned.setdefault(capability, []).extend(new_rows)
            status = REACTIVATE if inactive or deactivated else EXTEND if own else CREATE
            countries = ", ".join(sorted({str(r["country"]) for r in new_rows}))
            note = f"{len(new_rows)} fila(s), países: {countries}; catálogo de toda la plataforma"
            changes.append(
                Change(status, item, partial(_write_rows, additive, capability, new_rows), note)
            )
    return changes, planned


def _write_rows(registry: _AdditiveCatalog, capability: Capability, rows: list[_Row]) -> None:
    for row in rows:
        registry.register_provider(
            capability,
            ProviderRef(str(row["provider_id"]), str(row["version"])),
            countries=[str(row["country"])],
            document_types=[str(row["document_type"])],
            metadata=row.get("metadata"),
        )


def _bound_chain(
    settings: Settings, tenant: TenantId, capability: Capability
) -> tuple[str, ...] | None:
    """Vínculo guardado, sin filtrar por cobertura. El puerto no ofrece esta lectura."""
    table = resource("dynamodb", settings.region).Table(settings.resource_name("core"))
    item = table.get_item(
        Key={"PK": _pk(tenant), "SK": f"CAP#{capability}#1"}, ConsistentRead=True
    ).get("Item")
    if not item:
        return None
    return (str(item["primary_provider"]), *(str(f) for f in item["fallbacks"]))


def _binding_changes(settings: Settings, tenant: TenantId, spec: FlowSpec) -> list[Change]:
    registry = DynamoDbCapabilityRegistry(settings)
    changes: list[Change] = []
    for capability, chain in _chains(spec).items():
        item = f"TENANT#{tenant}/CAP#{capability}#1"
        write = partial(
            registry.bind_tenant, tenant, capability, primary=chain[0], fallbacks=chain[1:]
        )
        current = _bound_chain(settings, tenant, capability)
        if current is None:
            changes.append(Change(CREATE, item, write))
        elif current == chain:
            changes.append(Change(SAME, item))
        else:
            note = f"ahora: {', '.join(current)}; quedaría: {', '.join(chain)}"
            changes.append(Change(DIFFERS, item, write, note))
    return changes


def _grant_changes(authorization: DynamoDbAuthorizationProvider, request: Request) -> list[Change]:
    tenant = request.tenant_id
    wanted: dict[str, set[str]] = {PURGE_PRINCIPAL: set(PURGE_ACTIONS)}
    for client_id in request.clients:
        wanted.setdefault(client_id, set()).update(REQUESTER_ACTIONS)
    for client_id in request.reviewers:
        wanted.setdefault(client_id, set()).update(REVIEWER_ACTIONS)

    changes: list[Change] = []
    for principal, actions in wanted.items():
        item = f"TENANT#{tenant}/GRANT#{principal}"
        write = partial(authorization.put_grant, principal, tenant, sorted(actions))
        # Existencia aparte: una concesión vaciada a mano no es una que falte.
        exists = authorization._tenant_item(tenant, f"GRANT#{principal}") is not None
        current = {
            action
            for action in InMemoryAuthorizationProvider.ACTIONS
            if authorization.authorize(principal, tenant, action)
        }
        delta = [f"+{a}" for a in sorted(actions - current)]
        delta += [f"-{a}" for a in sorted(current - actions)]
        note = " ".join(delta)
        if not exists:
            changes.append(Change(CREATE, item, write, note))
        elif current == actions:
            changes.append(Change(SAME, item))
        else:
            changes.append(Change(DIFFERS, item, write, note))
    return changes


def _spec_change(
    repository: DynamoDbFlowSpecRepository, request: Request, spec: FlowSpec
) -> Change:
    item = f"SPEC#{spec.tenant}/FLOW#{spec.key}#v{spec.version}"
    scope = "afecta a TODOS los inquilinos" if spec.tenant == GLOBAL_TENANT else ""
    published = repository.get_version(spec.key, spec.version)
    if published is None:
        write = partial(repository.publish, scoped_document(request))
        return Change(CREATE, item, write, scope)
    if FlowSpec.parse(published).content_hash == spec.content_hash:
        return Change(SAME, item)
    return Change(BLOCKED, item, note="una versión publicada es inmutable: suba la versión")


def _config_change(config: DynamoDbConfigProvider, request: Request) -> Change:
    tenant = request.tenant_id
    item = f"TENANT#{tenant}/META"
    wanted = _tenant_config(request)
    # Lectura cruda: distingue «no existe» de una configuración guardada que no valida.
    stored = config._stored(tenant)
    if stored is None:
        return Change(CREATE, item, partial(config.put_tenant_config, tenant, wanted))
    merged = {**DEFAULT_TENANT_CONFIG, **stored}
    differing = sorted(k for k, v in wanted.items() if k != "active" and merged.get(k) != v)
    suspended = merged.get("active") is not True
    activate = suspended and request.reactivate
    # Se conservan las claves que este alta no gobierna, y `active` salvo `--reactivate`.
    data = {**stored, **wanted, "active": True if activate else stored.get("active", True)}
    write = partial(config.put_tenant_config, tenant, data)
    kept = "suspendido: sigue así (para reactivarlo use --reactivate)"
    note = kept if suspended and not activate else ""
    if differing:
        fields = ", ".join([*differing, "active"] if activate else differing)
        return Change(DIFFERS, item, write, "; ".join(filter(None, [f"campos: {fields}", note])))
    if activate:
        return Change(REACTIVATE, item, write, "campos: active")
    return Change(SAME, item, note=note)


def _resolution_problems(
    settings: Settings,
    request: Request,
    spec: FlowSpec,
    planned: Mapping[Capability, list[_Row]],
) -> list[Change]:
    """Compara la resolución de cada inquilino antes y después del alta. Solo lee."""
    repository = DynamoDbFlowSpecRepository(settings)
    before = load_flow_spec_registry(repository)
    after = load_flow_spec_registry(repository)
    try:
        after.publish(spec)
    except OnboardingError as error:
        note = f"{error.code}: {error.message}"
        return [Change(BLOCKED, f"resolución de {spec.key}", note=note)]

    new = request.tenant_id.value
    tenants = {new}
    specs = [*before.specs, spec]
    if spec.tenant == GLOBAL_TENANT:
        listed = {*settings.tenant_ids, *request.existing_tenants}
        if not listed:
            raise ConfigurationError(
                "publicar en GLOBAL exige la lista de inquilinos dados de alta "
                "(OG_TENANT_IDS o --existing-tenant)"
            )
        tenants |= listed | {s.tenant for s in before.specs if s.tenant != GLOBAL_TENANT}

    def values(attribute: str, any_value: str) -> list[str]:
        found = {v for s in specs for v in getattr(s.resolution, attribute)}
        return sorted((found - {"*"}) | ({any_value} if "*" in found else set()))

    keys = list(
        itertools.product(
            values("countries", _ANY[0]),
            values("document_types", _ANY[1]),
            values("tiers", _ANY[2]),
        )
    )
    current_catalog = DynamoDbCapabilityRegistry(settings)
    future_catalog = _SimulatedCatalog(settings, planned)
    chains = _chains(spec)

    def outcome(
        registry: FlowSpecRegistry,
        catalog: DynamoDbCapabilityRegistry,
        overrides: Mapping[Capability, tuple[str, ...]],
        tenant: str,
        key: tuple[str, str, str],
    ) -> tuple[str, str, str] | None:
        """`(spec, versión, problema)`, o `None` si nada aplica."""
        country, document_type, tier = key
        try:
            resolved = registry.resolve(
                tenant_id=tenant, country=country, document_type=document_type, tier=tier
            )
        except NoApplicableFlowSpecError:
            return None
        except OnboardingError as error:
            return ("", "", error.code)
        missing: set[str] = set()
        for step in resolved.spec.steps:
            capability = step.capability.capability
            chain = overrides.get(capability) or _bound_chain(
                settings, TenantId(tenant), capability
            )
            covering = catalog.list_providers(
                capability, country=country, document_type=document_type
            )
            if not set(chain or ()) & {p.provider_id for p in covering}:
                missing.add(str(capability))
        problem = f"sin proveedor para {', '.join(sorted(missing))}" if missing else ""
        return (resolved.spec.key, resolved.spec.version, problem)

    problems: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for tenant in sorted(tenants):
        for key in keys:
            old = outcome(before, current_catalog, {}, tenant, key)
            result = outcome(after, future_catalog, chains if tenant == new else {}, tenant, key)
            if result is None or not result[2]:
                continue
            ours = tenant == new and result[:2] == (spec.key, spec.version)
            if result == old and not ours:
                continue  # ya estaba así y este alta no lo cambia
            problems.setdefault((tenant, result[0], result[2]), key)
    return [
        Change(
            BLOCKED,
            f"resolución del inquilino {tenant} en {'/'.join(key)}",
            note=f"{flow or 'sin flujo'}: {problem}",
        )
        for (tenant, flow, problem), key in problems.items()
    ]


def build_plan(settings: Settings, request: Request) -> list[Change]:
    """Valida y compara con lo que hay. Solo lee."""
    spec = validate(request)
    if not settings.specs_bucket:
        raise ConfigurationError("falta el depósito de especificaciones (OG_SPECS_BUCKET)")
    catalog, planned = _catalog_changes(settings, request, spec)
    published = _spec_change(DynamoDbFlowSpecRepository(settings), request, spec)
    plan = [
        *catalog,
        *_binding_changes(settings, request.tenant_id, spec),
        *_grant_changes(DynamoDbAuthorizationProvider(settings), request),
        published,
        _config_change(DynamoDbConfigProvider(settings), request),
    ]
    if published.status != BLOCKED:
        plan += _resolution_problems(settings, request, spec, planned)
    return plan


def conflicts(plan: list[Change], *, overwrite: bool) -> list[Change]:
    return [c for c in plan if c.status == BLOCKED or (c.status == DIFFERS and not overwrite)]


def apply_plan(plan: list[Change], *, overwrite: bool) -> int:
    """Escribe, en orden. Con algún conflicto no escribe nada. Devuelve cuántos ítems escribió."""
    if conflicts(plan, overwrite=overwrite):
        raise ConfigurationError("hay ítems en conflicto: no se escribió nada")
    written = 0
    for change in plan:
        if change.write is not None:
            change.write()
            written += 1
    return written


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--env", required=True, choices=["dev", "stg", "prd"])
    parser.add_argument("--region", required=True)
    parser.add_argument("--specs-bucket", help="Si falta, se usa OG_SPECS_BUCKET.")
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--jurisdiction", required=True, help="País, por ejemplo MX o BO.")
    parser.add_argument("--tier", required=True, help="standard, premium, dedicated, regulated…")
    parser.add_argument("--decision-issuer", default=DecisionIssuer.SIGNALS_ONLY.value)
    parser.add_argument(
        "--client-id", action="append", default=[], help="Cliente solicitante (repetible)."
    )
    parser.add_argument(
        "--reviewer-client-id", action="append", default=[], help="Cliente revisor (repetible)."
    )
    parser.add_argument("--spec", required=True, type=Path, help="Especificación de flujo (JSON).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Solo mostrar (por defecto).")
    mode.add_argument("--apply", action="store_true", help="Escribir en AWS.")
    parser.add_argument("--overwrite", action="store_true", help="Reemplazar lo que difiere.")
    parser.add_argument(
        "--global-spec",
        action="store_true",
        help="Publicar la especificación en GLOBAL: afecta a todos los inquilinos.",
    )
    parser.add_argument(
        "--existing-tenant",
        action="append",
        default=[],
        help="Inquilino ya dado de alta que --global-spec debe comprobar (repetible).",
    )
    parser.add_argument(
        "--reactivate", action="store_true", help="Reactivar un inquilino suspendido."
    )
    parser.add_argument(
        "--reactivate-provider",
        action="append",
        default=[],
        help="Proveedor inactivo del catálogo que se reactiva (repetible).",
    )
    parser.add_argument(
        "--allow-dual-role",
        action="store_true",
        help="Admitir un mismo cliente como solicitante y revisor.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = dataclasses.replace(
            load_settings(), environment=args.env, region=args.region, cloud_provider="aws"
        )
        if args.specs_bucket:
            settings = dataclasses.replace(settings, specs_bucket=args.specs_bucket)
        request = Request(
            tenant_id=TenantId(args.tenant_id),
            jurisdiction=args.jurisdiction,
            tier=args.tier,
            decision_issuer=args.decision_issuer,
            clients=tuple(args.client_id),
            reviewers=tuple(args.reviewer_client_id),
            spec_document=json.loads(args.spec.read_text(encoding="utf-8")),
            global_spec=args.global_spec,
            existing_tenants=tuple(args.existing_tenant),
            reactivate=args.reactivate,
            reactivate_providers=tuple(args.reactivate_provider),
            allow_dual_role=args.allow_dual_role,
        )
        plan = build_plan(settings, request)
        for change in plan:
            note = f"  ({change.note})" if change.note else ""
            print(f"{change.status:<12} {change.item}{note}")

        if request.global_spec:
            print("\nAVISO: --global-spec publica para TODOS los inquilinos.")
        if set(request.clients) & set(request.reviewers):
            print("\nAVISO: un mismo cliente queda como solicitante y revisor.")
        blocked = conflicts(plan, overwrite=args.overwrite)
        if blocked:
            print(f"\n{len(blocked)} ítem(s) en conflicto: no se escribió nada.")
        elif args.apply:
            print(f"\nEscritos: {apply_plan(plan, overwrite=args.overwrite)} ítem(s).")
        else:
            print("\nSimulación: no se escribió nada. Use --apply para escribir.")
        _print_outside(request)
        return 1 if blocked else 0
    except (OSError, ValueError) as error:
        print(f"Entrada no válida: {error}", file=sys.stderr)
        return 2
    except OnboardingError as error:
        print(f"{error.code}: {error.message}", file=sys.stderr)
        return 2
    except Exception as error:
        # Solo el tipo: el mensaje del SDK puede citar ARN, cuentas o valores.
        print(f"Error al hablar con AWS: {type(error).__name__}", file=sys.stderr)
        return 3


def _print_outside(request: Request) -> None:
    tenant = request.tenant_id
    print("\nFuera de este script:")
    print(
        "  - El vínculo de cada cliente de Cognito con su inquilino lo escribe Terraform, "
        "que crea los clientes. Sin él, Cognito no emite token."
    )
    print(f"  - Agregar {tenant} a OG_TENANT_IDS (barrido de retención).")
    if request.tier.lower() in DEDICATED_TIERS:
        print(f"  - Agregar {tenant} a OG_DEDICATED_KEY_TENANTS y crear su CMK con Terraform.")


if __name__ == "__main__":
    sys.exit(main())
