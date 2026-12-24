#!/usr/bin/env python3
"""Alta y suspensión de un inquilino y publicación de especificaciones globales (ADR-0020).

Simula por defecto: muestra los cambios, su efecto en todos los inquilinos y una huella.
Escribe solo con `--apply --plan <huella>`, que recalcula y rechaza si algo cambió.

Uso:
    python scripts/provision.py onboard --request alta.json [--spec flujo.json] \\
        --requester-client <id> --reviewer-client <id> [--apply --plan <huella> --actor <quién>]
    python scripts/provision.py publish-global --spec flujo.json [--apply ...]
    python scripts/provision.py suspend --tenant-id T \\
        --requester-client <id> --reviewer-client <id> [--apply ...]

Suspender cierra la API al inquilino y es requisito de su baja (ADR-0024); se revierte con
`onboard --reactivate`.

Retención legal en `config` (plazos sin verificar con asesoría legal): rige el mayor entre el
del país y `retention.kyc_file_retention_days`; `retention.regulated_entity: false` solo con
instrucción escrita del responsable. Una jurisdicción sin ninguno de los dos plazos se rechaza.

`alta.json`:
    {"tenant_id": "acme",
     "config": {"jurisdiction": "BO", "tier": "standard", "thresholds": {}},
     "providers": [{"capability": "ocr.document.v1", "provider_id": "textract_ocr",
                    "version": "1.0.0", "countries": ["BO"], "document_types": ["*"]}]}

La configuración del proceso sale de las variables `OG_*`. En AWS: `OG_CLOUD_PROVIDER=aws`,
`OG_ENVIRONMENT`, `OG_REGION`, `OG_SPECS_BUCKET` y, para aplicar, `OG_DESTINATION_NAME`. En
Google: `OG_CLOUD_PROVIDER=gcp`, `OG_GCP_PROJECT`, `OG_FIRESTORE_PLATFORM_DATABASE` (la base de
plataforma, la única que toca el alta) y, si la de operación no es la base por defecto,
`OG_FIRESTORE_DATABASE`: ambas deben ser distintas. En Google, quien ejecuta necesita figurar en
`provisioning_operator_members` de Terraform (ADR-0023).

Códigos de salida: 0 correcto, 1 bloqueado, 2 entrada inválida, 3 error del proveedor de nube.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from onboarding_generico.application.provision_tenant import (
    ACCESS_WARNING,
    DELEGATION_WARNING,
    ApplyProvisioningPlan,
    OnboardingCommand,
    PlanGlobalPublication,
    PlanTenantOnboarding,
    PlanTenantSuspension,
    ProvisioningPlan,
    parse_providers,
)
from onboarding_generico.application.provisioning_impact import Outcome
from onboarding_generico.config import load_settings
from onboarding_generico.container import build_provisioning
from onboarding_generico.domain.enums import Capability
from onboarding_generico.domain.tenancy import PUBLIC_CONFIG_FIELDS
from onboarding_generico.errors import (
    ConcurrencyError,
    ConfigurationError,
    DomainError,
    IntegrityError,
    MissingDependencyError,
    OnboardingError,
    ValidationError,
)
from onboarding_generico.observability import configure_logging
from onboarding_generico.ports.provisioning import (
    BindingChange,
    CoverageChange,
    CoverageRow,
    GrantChange,
    ProvisioningRepository,
    SpecPublication,
    TenantConfigChange,
    TenantRegistration,
)

OK, BLOCKED, INVALID, CLOUD_ERROR = 0, 1, 2, 3
#: Tope de cada archivo de entrada, holgado para una especificación.
MAX_INPUT_BYTES = 1_000_000


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--apply", action="store_true", help="Escribe (exige --plan y --actor).")
    common.add_argument("--plan", help="Huella mostrada por la simulación.")
    common.add_argument(
        "--actor",
        help="Quién dice aplicar. Es declarativo: la identidad real es la del rol que ejecuta.",
    )

    common.add_argument(
        "--allow-inmemory",
        action="store_true",
        help="Solo para pruebas: permite --apply sobre el adaptador en memoria.",
    )

    common.add_argument(
        "--acknowledge-chain-break",
        metavar="MOTIVO",
        help="Aplica aunque el registro de cambios vigente no verifique; el motivo queda escrito. "
        "No incluya datos personales.",
    )

    parser = argparse.ArgumentParser(
        description="Alta de inquilinos y publicación de especificaciones globales."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    onboard = commands.add_parser("onboard", parents=[common], help="Alta de un inquilino.")
    onboard.add_argument("--request", required=True, type=Path, help="Documento de alta (JSON).")
    onboard.add_argument("--spec", type=Path, help="Especificación a publicar para el inquilino.")
    onboard.add_argument("--requester-client", required=True)
    onboard.add_argument("--reviewer-client", required=True)
    onboard.add_argument("--reactivate", action="store_true")
    onboard.add_argument("--reactivate-provider", action="store_true")
    onboard.add_argument("--allow-dual-role", action="store_true")
    onboard.add_argument("--overwrite", action="store_true")
    onboard.add_argument(
        "--revoke-unlisted",
        action="store_true",
        help="Deja sin acciones a los principales que no figuran en el pedido.",
    )
    onboard.add_argument("--replace-binding", action="append", default=[], metavar="CAPACIDAD")
    publish = commands.add_parser(
        "publish-global", parents=[common], help="Publica una especificación GLOBAL."
    )
    publish.add_argument("--spec", required=True, type=Path)
    suspend = commands.add_parser("suspend", parents=[common], help="Suspende un inquilino.")
    suspend.add_argument("--tenant-id", required=True)
    suspend.add_argument("--requester-client", required=True)
    suspend.add_argument("--reviewer-client", required=True)
    suspend.add_argument("--allow-dual-role", action="store_true")
    commands.add_parser("verify-chain", help="Verifica el registro de cambios completo. Solo lee.")
    return parser


def _load(path: Path) -> Mapping[str, Any]:
    try:
        with path.open("rb") as handle:
            content = handle.read(MAX_INPUT_BYTES + 1)
        if len(content) > MAX_INPUT_BYTES:
            raise ValidationError(f"{path} supera {MAX_INPUT_BYTES} bytes", field="file")
        document = json.loads(content.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValidationError(f"no se pudo leer un JSON válido en {path}", field="file") from exc
    if not isinstance(document, Mapping):
        raise ValidationError(f"{path} debe contener un objeto JSON", field="file")
    return document


def _plan(args: argparse.Namespace, repository: ProvisioningRepository) -> ProvisioningPlan:
    if args.command == "publish-global":
        return PlanGlobalPublication(repository).execute(_load(args.spec))
    if args.command == "suspend":
        return PlanTenantSuspension(repository).execute(
            args.tenant_id,
            requester_client=args.requester_client,
            reviewer_client=args.reviewer_client,
            allow_dual_role=args.allow_dual_role,
        )
    request = _load(args.request)
    if set(request) - {"tenant_id", "config", "providers"}:
        raise ValidationError("el documento de alta tiene campos desconocidos", field="request")
    config = request.get("config", {})
    if not isinstance(config, Mapping):
        raise ValidationError("'config' debe ser un objeto", field="config")
    try:
        replaced = frozenset(Capability(name) for name in args.replace_binding)
    except ValueError as exc:
        raise ValidationError("capacidad desconocida", field="replace_binding") from exc
    command = OnboardingCommand(
        tenant_id=str(request.get("tenant_id", "")),
        requester_client=args.requester_client,
        reviewer_client=args.reviewer_client,
        config=config,
        providers=parse_providers(request.get("providers")),
        spec_document=_load(args.spec) if args.spec else None,
        reactivate=args.reactivate,
        reactivate_provider=args.reactivate_provider,
        allow_dual_role=args.allow_dual_role,
        overwrite=args.overwrite,
        revoke_unlisted=args.revoke_unlisted,
        replace_bindings=replaced,
    )
    return PlanTenantOnboarding(repository).execute(command)


# -- Salida ---------------------------------------------------------------------


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _row(row: CoverageRow | None) -> str:
    return "(sin fila)" if row is None else f"activo={row.active}"


def _describe_changes(plan: ProvisioningPlan) -> list[str]:
    lines: list[str] = []
    for change in plan.changes:
        if isinstance(change, TenantRegistration):
            lines.append(f"  directorio: + {change.tenant_id}")
        elif isinstance(change, TenantConfigChange):
            before = change.before or {}
            for name in sorted(set(before) | set(change.after)):
                old, new = before.get(name), change.after.get(name)
                if old == new:
                    continue
                if name in PUBLIC_CONFIG_FIELDS:
                    lines.append(f"  configuración {name}: {_json(old)} -> {_json(new)}")
                else:
                    lines.append(f"  configuración {name}: cambia (valor no mostrado)")
        elif isinstance(change, GrantChange):
            old_actions = set(change.before or ())
            delta = [f"+{a}" for a in sorted(set(change.after) - old_actions)]
            delta += [f"-{a}" for a in sorted(old_actions - set(change.after))]
            lines.append(f"  concesiones {change.principal}: {' '.join(delta)}")
        elif isinstance(change, BindingChange):
            previous = list(change.before.chain) if change.before else []
            lines.append(
                f"  vínculo {change.capability}: {_json(previous)} -> "
                f"{_json(list(change.after.chain))}"
            )
        elif isinstance(change, CoverageChange):
            row = change.after
            lines.append(
                f"  catálogo {row.capability} {row.provider_id}@{row.version} "
                f"{row.country}/{row.document_type}: {_row(change.before)} -> {_row(row)}"
            )
        elif isinstance(change, SpecPublication):
            lines.append(f"  especificación {change.key} {change.version}: + {change.content_hash}")
    return lines


def _outcome(outcome: Outcome) -> str:
    detail = ""
    if outcome.spec_key:
        detail = f" {outcome.spec_key}@{outcome.spec_version}"
    if outcome.chains:
        detail += " " + ",".join("+".join(chain) for _, chain in outcome.chains)
    if outcome.missing:
        detail += f" faltan {','.join(outcome.missing)}"
    if outcome.code:
        detail += f" {outcome.code}"
    return f"{outcome.kind}{detail}"


def _describe_impacts(plan: ProvisioningPlan) -> list[str]:
    """Una línea por cambio distinto y país; los documentos y niveles se agrupan."""
    grouped: dict[tuple[str, str, str, str, str], list[str]] = {}
    for impact in plan.impacts:
        verdict = "BLOQUEA" if impact.blocking else "informa"
        group = (
            impact.tenant_id,
            impact.key.country,
            _outcome(impact.before),
            _outcome(impact.after),
            f"{verdict}: {impact.reason}",
        )
        grouped.setdefault(group, []).append(f"{impact.key.document_type}/{impact.key.tier}")
    return [
        f"  {tenant} {country} [{', '.join(keys)}]\n"
        f"      antes:   {before}\n      después: {after}\n      {verdict}"
        for (tenant, country, before, after, verdict), keys in sorted(grouped.items())
    ]


def render(plan: ProvisioningPlan) -> str:
    access = [f"  {note}" for note in plan.notes if note.startswith(ACCESS_WARNING)]
    delegation = [f"  {note}" for note in plan.notes if note.startswith(DELEGATION_WARNING)]
    highlighted = (ACCESS_WARNING, DELEGATION_WARNING)
    sections: list[tuple[str, Sequence[str]]] = [
        ("Incumplimientos ya vigentes en Bolivia", delegation),
        ("Accesos que se conservan", access),
        ("Cambios (antes -> después)", _describe_changes(plan) or ["  ninguno"]),
        ("Impacto por inquilino y país", _describe_impacts(plan) or ["  ninguno"]),
        (
            "Umbrales efectivos",
            [f"  {k} = {v}" for k, v in sorted(plan.effective_thresholds.items())],
        ),
        ("Avisos", [f"  {n}" for n in plan.notes if not n.startswith(highlighted)]),
        ("Bloqueos", [f"  {reason}" for reason in plan.blockers]),
    ]
    lines: list[str] = []
    for title, body in sections:
        if body:
            lines.append(f"\n{title}")
            lines.extend(body)
    lines.append(f"\nDestino: {plan.destination}")
    lines.append(f"Revisión leída: {plan.revision}")
    lines.append(f"Huella del plan: {plan.plan_hash}")
    return "\n".join(lines)


def _verify(repository: ProvisioningRepository) -> int:
    report = repository.verify_history()
    print(f"Destino: {report.destination}")
    print(f"Revisión: {report.revision}. Registros: {report.records}.")
    for title, body in (
        ("Rupturas reconocidas", report.acknowledged),
        ("Problemas", report.problems),
    ):
        if body:
            print(f"\n{title}")
            for line in body:
                print(f"  {line}")
    if report.problems:
        return BLOCKED
    print("\nEl registro de cambios verifica.")
    return OK


def _run(args: argparse.Namespace) -> int:
    if args.command == "verify-chain":
        return _verify(build_provisioning(load_settings()))
    if args.acknowledge_chain_break is not None and not args.apply:
        raise ValidationError(
            "--acknowledge-chain-break solo se usa con --apply", field="acknowledge_chain_break"
        )
    if args.apply and not (args.plan and args.actor):
        raise ValidationError("--apply exige --plan y --actor", field="apply")
    settings = load_settings()
    if args.apply and settings.cloud_provider == "inmemory" and not args.allow_inmemory:
        raise ValidationError(
            "OG_CLOUD_PROVIDER es 'inmemory': nada se guardaría. Defina OG_CLOUD_PROVIDER=aws o gcp "
            "(o use --allow-inmemory solo para pruebas)",
            field="apply",
        )
    if args.apply and settings.cloud_provider == "aws" and not settings.destination_name:
        raise ValidationError(
            "--apply exige OG_DESTINATION_NAME: el nombre que distingue este destino de otra "
            "cuenta con el mismo entorno",
            field="apply",
        )
    repository = build_provisioning(settings)
    plan = _plan(args, repository)
    print(render(plan))
    if not plan.accepted:
        print("\nBloqueado: no se escribió nada.")
        return BLOCKED
    if not args.apply:
        print("\nSimulación: no se escribió nada. Para aplicar: --apply --plan <huella> --actor")
        return OK
    revision = ApplyProvisioningPlan(repository).execute(
        plan,
        confirmed_hash=args.plan,
        actor=args.actor,
        acknowledge_chain_break=args.acknowledge_chain_break,
    )
    print(f"\nAplicado. Revisión: {revision}")
    if any(isinstance(change, SpecPublication) for change in plan.changes):
        print(
            "Renueve la función de la API: el registro de flujos se carga una vez por proceso "
            "y el flujo nuevo no se verá hasta entonces."
        )
    return OK


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    # Los registros de la biblioteca no deben mezclarse con la salida del operador.
    configure_logging(level="CRITICAL")
    try:
        return _run(args)
    except (ConcurrencyError, DomainError, IntegrityError) as exc:
        print(f"Bloqueado: {exc.message}", file=sys.stderr)
        return BLOCKED
    except (ValidationError, ConfigurationError, MissingDependencyError) as exc:
        print(f"Entrada inválida ({exc.code}): {exc.message}", file=sys.stderr)
        return INVALID
    except OnboardingError as exc:
        print(f"Error ({exc.code}): {exc.message}", file=sys.stderr)
        return CLOUD_ERROR
    except Exception as exc:
        # El mensaje del SDK puede traer identificadores de cuenta: solo el código.
        response = getattr(exc, "response", None)
        error = response.get("Error", {}) if isinstance(response, Mapping) else {}
        code = error.get("Code") or type(exc).__name__
        print(f"Error del proveedor de nube: {code}", file=sys.stderr)
        return CLOUD_ERROR


if __name__ == "__main__":
    sys.exit(main())
