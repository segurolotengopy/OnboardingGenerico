#!/usr/bin/env python3
"""Alta idempotente de un inquilino en AWS.

Deja, mediante los adaptadores del propio paquete, los ítems que el código lee: catálogo de
capacidades y vínculos del inquilino (derivados de la especificación), permisos de los
clientes de servicio y del servicio de purga, especificación de flujo publicada y
configuración del inquilino. La configuración se escribe al final, así que el inquilino no
queda activo con el alta a medias.

Sin `--apply` no escribe nada: solo lee y muestra lo que haría. Lo que ya existe y es
distinto no se pisa sin `--overwrite`. Una versión publicada de una especificación y la
cobertura del catálogo de plataforma no se pisan nunca.

No crea claves ni llama a KMS: la clave del inquilino la crea la aplicación en el primer uso.

No escribe el vínculo cliente de Cognito → inquilino (`PLATFORM#CONFIG`): el paquete no tiene
un adaptador que lo escriba. El script lista esos ítems como pendientes.

Uso:
    python scripts/seed_tenant.py --env dev --region REGION --specs-bucket DEPOSITO \\
        --tenant-id acme --jurisdiction MX --tier standard \\
        --client-id ID_DEL_CLIENTE --spec flujo.json [--apply]
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onboarding_generico.adapters.aws.persistence import (
    DynamoDbCapabilityRegistry,
    DynamoDbFlowSpecRepository,
)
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
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.validator import (
    CapabilityCatalog,
    FlowSpecValidator,
)
from onboarding_generico.config import Settings, load_settings
from onboarding_generico.domain.enums import Capability, DecisionIssuer
from onboarding_generico.domain.value_objects import ProviderRef, TenantId
from onboarding_generico.errors import ConfigurationError, OnboardingError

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
SAME = "sin cambios"
DIFFERS = "difiere"
BLOCKED = "bloqueado"


@dataclass(frozen=True)
class Request:
    tenant_id: TenantId
    jurisdiction: str
    tier: str
    decision_issuer: str
    clients: tuple[str, ...]
    reviewers: tuple[str, ...]
    spec_document: Mapping[str, Any]


@dataclass(frozen=True)
class Change:
    status: str
    item: str
    write: Callable[[], object] | None = None
    note: str = ""


def _tenant_config(request: Request) -> dict[str, Any]:
    return {
        "active": True,
        "jurisdiction": request.jurisdiction,
        "tier": request.tier,
        "decision_issuer": request.decision_issuer,
    }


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

    spec = FlowSpec.parse(request.spec_document)
    FlowSpecValidator(CapabilityCatalog()).validate(spec).raise_if_failed()
    if spec.tenant not in {"GLOBAL", tenant.value}:
        raise ConfigurationError("la especificación pertenece a otro inquilino")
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


def _catalog_changes(registry: DynamoDbCapabilityRegistry, spec: FlowSpec) -> list[Change]:
    resolution = spec.resolution
    changes: list[Change] = []
    for capability, chain in _chains(spec).items():
        for provider_id in chain:
            item = f"catálogo {capability} / {provider_id}"
            if not registry.is_registered(capability, provider_id):
                write = partial(
                    registry.register_provider,
                    capability,
                    ProviderRef(provider_id, PROVIDER_VERSION),
                    countries=resolution.countries,
                    document_types=resolution.document_types,
                )
                changes.append(Change(CREATE, item, write))
                continue
            covered = all(
                any(
                    p.provider_id == provider_id
                    for p in registry.list_providers(
                        capability, country=country, document_type=document_type
                    )
                )
                for country in resolution.countries
                for document_type in resolution.document_types
            )
            if covered:
                changes.append(Change(SAME, item))
            else:
                note = "inactivo o sin cobertura de la spec; el catálogo es de toda la plataforma"
                changes.append(Change(BLOCKED, item, note=note))
    return changes


def _binding_changes(
    registry: DynamoDbCapabilityRegistry, tenant: TenantId, spec: FlowSpec
) -> list[Change]:
    bound = set(registry.tenant_capabilities(tenant))
    changes: list[Change] = []
    for capability, chain in _chains(spec).items():
        item = f"TENANT#{tenant}/CAP#{capability}#1"
        write = partial(
            registry.bind_tenant, tenant, capability, primary=chain[0], fallbacks=chain[1:]
        )
        if capability not in bound:
            changes.append(Change(CREATE, item, write))
            continue
        matches = all(
            tuple(
                p.provider_id
                for p in registry.resolve_provider(
                    tenant, capability, country=country, document_type=document_type
                )
            )
            == chain
            for country in spec.resolution.countries
            for document_type in spec.resolution.document_types
        )
        changes.append(Change(SAME, item) if matches else Change(DIFFERS, item, write))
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
        if authorization._tenant_item(tenant, f"GRANT#{principal}") is None:
            changes.append(Change(CREATE, item, write))
            continue
        current = {
            action
            for action in InMemoryAuthorizationProvider.ACTIONS
            if authorization.authorize(principal, tenant, action)
        }
        changes.append(Change(SAME, item) if current == actions else Change(DIFFERS, item, write))
    return changes


def _spec_change(
    repository: DynamoDbFlowSpecRepository, request: Request, spec: FlowSpec
) -> Change:
    item = f"SPEC#{spec.tenant}/FLOW#{spec.key}#v{spec.version}"
    published = repository.get_version(spec.key, spec.version)
    if published is None:
        return Change(CREATE, item, partial(repository.publish, request.spec_document))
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
    differing = sorted(key for key, value in wanted.items() if merged.get(key) != value)
    if not differing and merged.get("active") is True:
        return Change(SAME, item)
    # Con `--overwrite` se conservan las claves ajustadas a mano que este alta no gobierna.
    write = partial(config.put_tenant_config, tenant, {**stored, **wanted})
    return Change(DIFFERS, item, write, note="campos: " + ", ".join(differing))


def build_plan(settings: Settings, request: Request) -> list[Change]:
    """Valida y compara con lo que hay. Solo lee."""
    spec = validate(request)
    if not settings.specs_bucket:
        raise ConfigurationError("falta el depósito de especificaciones (OG_SPECS_BUCKET)")
    registry = DynamoDbCapabilityRegistry(settings)
    return [
        *_catalog_changes(registry, spec),
        *_binding_changes(registry, request.tenant_id, spec),
        *_grant_changes(DynamoDbAuthorizationProvider(settings), request),
        _spec_change(DynamoDbFlowSpecRepository(settings), request, spec),
        _config_change(DynamoDbConfigProvider(settings), request),
    ]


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
        )
        plan = build_plan(settings, request)
        for change in plan:
            note = f"  ({change.note})" if change.note else ""
            print(f"{change.status:<12} {change.item}{note}")

        blocked = conflicts(plan, overwrite=args.overwrite)
        if blocked:
            print(f"\n{len(blocked)} ítem(s) en conflicto: no se escribió nada.")
        elif args.apply:
            print(f"\nEscritos: {apply_plan(plan, overwrite=args.overwrite)} ítem(s).")
        else:
            print("\nSimulación: no se escribió nada. Use --apply para escribir.")
        _print_pending(request)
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


def _print_pending(request: Request) -> None:
    tenant = request.tenant_id
    print("\nPendiente fuera de este script:")
    for client_id in dict.fromkeys((*request.clients, *request.reviewers)):
        print(
            f"  - PLATFORM#CONFIG/KEY#cognito/clients/{client_id}/tenant_id = {tenant} "
            "(sin él, Cognito no emite token)"
        )
    print(f"  - Agregar {tenant} a OG_TENANT_IDS (barrido de retención).")
    if request.tier.lower() in DEDICATED_TIERS:
        print(f"  - Agregar {tenant} a OG_DEDICATED_KEY_TENANTS y crear su CMK con Terraform.")


if __name__ == "__main__":
    sys.exit(main())
