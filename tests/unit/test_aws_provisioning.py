"""Adaptador de AWS del plano de control, sobre dobles: atomicidad, concurrencia y cortes.

Incluye la equivalencia del evaluador con la resolución real y la propiedad de que ningún plan
aceptado empeora a otro inquilino.
"""

from __future__ import annotations

import contextlib
import json
import random
from dataclasses import replace
from typing import Any

import pytest
from provisioning_aws_fake import Aws, CutError, install
from provisioning_support import PROVIDERS, spec_document, without_mrz

from onboarding_generico.adapters.aws.persistence import (
    DynamoDbCapabilityRegistry,
    DynamoDbFlowSpecRepository,
)
from onboarding_generico.adapters.aws.provisioning import DynamoDbProvisioningRepository
from onboarding_generico.adapters.aws.spec_registry import load_flow_spec_registry
from onboarding_generico.adapters.aws.tenant_config import (
    DynamoDbAuthorizationProvider,
    DynamoDbConfigProvider,
)
from onboarding_generico.adapters.provisioning_common import record_digest
from onboarding_generico.application.provision_tenant import (
    ApplyProvisioningPlan,
    OnboardingCommand,
    PlanGlobalPublication,
    PlanTenantOnboarding,
    ProviderRequest,
    ProvisioningPlan,
)
from onboarding_generico.application.provisioning_impact import (
    OutcomeKind,
    ResolutionKey,
    compare,
    evaluate,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import Capability
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import (
    ConcurrencyError,
    DomainError,
    IntegrityError,
    NoApplicableFlowSpecError,
    OnboardingError,
    SpecValidationError,
    ValidationError,
)
from onboarding_generico.ports.provisioning import (
    CoverageChange,
    GrantChange,
    ProvisioningChangeSet,
    TenantConfigChange,
)

SETTINGS = Settings(specs_bucket="specs")
TENANTS = ("acme", "globex", "initech")


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> Aws:
    fake = install(monkeypatch)
    for tenant in TENANTS:
        fake.bind_client(f"{tenant}-req", tenant)
        fake.bind_client(f"{tenant}-rev", tenant)
    return fake


def _repository() -> DynamoDbProvisioningRepository:
    return DynamoDbProvisioningRepository(SETTINGS)


def _providers(
    countries: tuple[str, ...] = ("*",),
    providers: dict[Capability, str] = PROVIDERS,
) -> tuple[ProviderRequest, ...]:
    return tuple(ProviderRequest(c, p, "1.0.0", countries, ("*",)) for c, p in providers.items())


def _command(tenant: str = "acme", **overrides: Any) -> OnboardingCommand:
    values: dict[str, Any] = {
        "tenant_id": tenant,
        "requester_client": f"{tenant}-req",
        "reviewer_client": f"{tenant}-rev",
        "providers": _providers(),
        "spec_document": spec_document(name=f"Flow-{tenant}"),
    }
    return OnboardingCommand(**{**values, **overrides})


def _onboard(tenant: str = "acme", **overrides: Any) -> ProvisioningPlan:
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(_command(tenant, **overrides))
    assert plan.accepted, plan.blockers
    ApplyProvisioningPlan(repository).execute(plan, confirmed_hash=plan.plan_hash, actor="op")
    return plan


def _publish(document: dict[str, Any]) -> ProvisioningPlan:
    repository = _repository()
    plan = PlanGlobalPublication(repository).execute(document)
    assert plan.accepted, plan.blockers
    ApplyProvisioningPlan(repository).execute(plan, confirmed_hash=plan.plan_hash, actor="op")
    return plan


def _items(aws: Aws, partition: str) -> list[dict[str, Any]]:
    table = aws.tables.get("og-dev-core", {})
    return [table[key] for key in sorted(table) if key[0] == partition]


def test_simulating_writes_nothing(aws: Aws) -> None:
    PlanTenantOnboarding(_repository()).execute(_command())
    PlanGlobalPublication(_repository()).execute(spec_document())
    assert aws.writes == 0
    assert not aws.objects


def test_each_environment_gives_a_different_hash(aws: Aws) -> None:
    plans = [
        PlanGlobalPublication(
            DynamoDbProvisioningRepository(Settings(environment=name, specs_bucket="specs"))
        ).execute(spec_document())
        for name in ("dev", "prd")
    ]
    assert [p.destination for p in plans] == [
        "aws:us-east-1:og-dev-core",
        "aws:us-east-1:og-prd-core",
    ]
    assert plans[0].plan_hash != plans[1].plan_hash


def test_onboarding_is_read_back_by_the_runtime_and_a_second_run_changes_nothing(
    aws: Aws,
) -> None:
    _onboard()
    acme = TenantId("acme")
    assert DynamoDbConfigProvider(SETTINGS).is_tenant_active(acme)
    authorization = DynamoDbAuthorizationProvider(SETTINGS)
    assert authorization.authorize("acme-req", acme, "session:create")
    assert not authorization.authorize("acme-req", acme, "review:resolve")
    assert authorization.authorize("acme-rev", acme, "review:resolve")
    assert authorization.authorize("svc-gdpr", acme, "tenant:purge")
    assert [i["SK"] for i in _items(aws, "PLATFORM#TENANTS")] == ["TENANT#acme"]

    writes = aws.writes
    again = _onboard()
    assert not again.changes
    assert aws.writes == writes


def test_a_revoked_client_is_denied_by_the_runtime(aws: Aws) -> None:
    _onboard()
    aws.bind_client("acme-req2", "acme")
    _onboard(requester_client="acme-req2", revoke_unlisted=True)
    authorization = DynamoDbAuthorizationProvider(SETTINGS)
    acme = TenantId("acme")
    assert authorization.authorize("acme-req2", acme, "session:create")
    assert not authorization.authorize("acme-req", acme, "session:create")


def _records(aws: Aws) -> list[dict[str, Any]]:
    return [i for i in _items(aws, "PLATFORM#PROVISIONING") if i["SK"].startswith("CHANGE#")]


def test_the_record_keeps_the_values_that_changed(aws: Aws) -> None:
    _onboard()
    _onboard(config={"thresholds": {"liveness_min": 0.5}}, overwrite=True)
    (entry,) = [
        e for e in json.loads(_records(aws)[-1]["changes"]) if e["type"] == "TenantConfigChange"
    ]
    assert entry["before"]["thresholds"]["liveness_min"] == 0.90
    assert entry["after"]["thresholds"]["liveness_min"] == 0.5


def test_turning_off_the_mrz_requirement_is_recorded_and_read_back(aws: Aws) -> None:
    _onboard()
    _onboard(config={"thresholds": {"require_mrz": False}}, overwrite=True)
    (entry,) = [
        e for e in json.loads(_records(aws)[-1]["changes"]) if e["type"] == "TenantConfigChange"
    ]
    assert entry["before"]["thresholds"]["require_mrz"] is True
    assert entry["after"]["thresholds"]["require_mrz"] is False
    thresholds = DynamoDbConfigProvider(SETTINGS).get_thresholds(TenantId("acme"))
    assert not thresholds["require_mrz"]


_FIRST = ("PLATFORM#PROVISIONING", "CHANGE#0000000001")
_HEAD = ("PLATFORM#PROVISIONING", "REVISION")


def _tamper(aws: Aws, how: str) -> None:
    table = aws.tables["og-dev-core"]
    last = max(key for key in table if key[1].startswith("CHANGE#"))
    if how == "last":
        table[last]["declared_actor"] = "otro"
    elif how == "deleted":
        del table[last]
    elif how == "occupied":
        following = f"CHANGE#{table[_HEAD]['revision'] + 1:010d}"
        table["PLATFORM#PROVISIONING", following] = {**table[last], "SK": following}
    elif how == "appended":
        table["PLATFORM#PROVISIONING", "CHANGE#9999999999"] = dict(table[last])
    elif how == "head":
        table[_HEAD]["change_hash"] = "0" * 64
    else:
        table[_FIRST]["declared_actor"] = "otro"


def _apply_next(acknowledge: str | None = None) -> int:
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(_command("initech"))
    assert plan.accepted, plan.blockers
    return ApplyProvisioningPlan(repository).execute(
        plan, confirmed_hash=plan.plan_hash, actor="op", acknowledge_chain_break=acknowledge
    )


@pytest.mark.parametrize("how", ["last", "deleted", "occupied", "head"])
def test_a_broken_last_record_stops_the_next_change(aws: Aws, how: str) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(aws, how)
    writes = aws.writes
    with pytest.raises(IntegrityError):
        _apply_next()
    assert aws.writes == writes
    assert _repository().verify_history().problems


@pytest.mark.parametrize("how", ["last", "deleted", "occupied", "head"])
def test_an_acknowledged_break_is_written_and_the_chain_goes_on(aws: Aws, how: str) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(aws, how)
    revision = _apply_next("restauración desde copia")
    record = aws.tables["og-dev-core"]["PLATFORM#PROVISIONING", f"CHANGE#{revision:010d}"]
    broken = json.loads(record["chain_break"])
    assert broken["reason"] == "restauración desde copia"
    assert {"expected_hash", "found_hash"} <= set(broken)
    report = _repository().verify_history()
    assert report.acknowledged == (f"CHANGE#{revision:010d}: restauración desde copia",)
    gap = f"CHANGE#{revision:010d}: salto de numeración, se esperaba {revision - 1:010d}"
    if how == "deleted":
        # Reconocer el borrado no lo oculta: el número que falta sigue siendo un problema.
        assert report.problems == (gap,)
    elif how == "head":
        assert report.problems == ()
    # El cambio siguiente ya no pide reconocimiento.
    _onboard("initech", config={"thresholds": {"liveness_min": 0.5}}, overwrite=True)


def test_a_foreign_record_with_a_higher_number_is_reported_and_does_not_obstruct(
    aws: Aws,
) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(aws, "appended")
    _apply_next()
    assert any("no encadena" in problem for problem in _repository().verify_history().problems)


def test_a_forged_chain_break_does_not_hide_a_deleted_record(aws: Aws) -> None:
    for tenant in ("acme", "globex", "initech"):
        _onboard(tenant)
    table = aws.tables["og-dev-core"]
    last = table[_HEAD]["revision"]
    del table["PLATFORM#PROVISIONING", f"CHANGE#{last - 1:010d}"]
    third = table["PLATFORM#PROVISIONING", f"CHANGE#{last:010d}"]
    third["chain_break"] = json.dumps({"reason": "falso"})
    body = {k: v for k, v in third.items() if k != "change_hash"}
    third["change_hash"] = record_digest({**body, "revision": int(body["revision"])})
    table[_HEAD]["change_hash"] = third["change_hash"]
    report = _repository().verify_history()
    assert report.problems == (
        f"CHANGE#{last:010d}: salto de numeración, se esperaba {last - 1:010d}",
    )


@pytest.mark.parametrize("stored", ["no es JSON", "[1]"])
def test_an_unreadable_chain_break_is_reported_and_does_not_abort(aws: Aws, stored: str) -> None:
    _onboard("acme")
    aws.tables["og-dev-core"][_FIRST]["chain_break"] = stored
    problems = _repository().verify_history().problems
    assert any("no se puede leer" in problem for problem in problems)


def test_an_old_tampered_record_is_found_only_by_the_full_verification(aws: Aws) -> None:
    _onboard("acme")
    _onboard("globex")
    assert _repository().verify_history().problems == ()
    _tamper(aws, "first")
    _apply_next()
    (problem,) = _repository().verify_history().problems
    assert problem.startswith("CHANGE#0000000001")


@pytest.mark.parametrize("reason", ["motivo", "  ", "x" * 501])
def test_a_break_is_only_acknowledged_when_there_is_one_and_with_a_reason(
    aws: Aws, reason: str
) -> None:
    _onboard("acme")
    writes = aws.writes
    with pytest.raises(ValidationError):
        _apply_next(reason)
    assert aws.writes == writes


def test_more_than_a_hundred_operations_are_batched_and_chained(aws: Aws) -> None:
    countries = tuple(f"{a}{b}" for a in "BC" for b in "ABCDEFGHIJ")
    _onboard(providers=_providers((*countries, "*")))
    assert len(aws.transactions) > 2
    records = [i for i in _items(aws, "PLATFORM#PROVISIONING") if i["SK"].startswith("CHANGE#")]
    assert [r["revision"] for r in records] == list(range(1, len(aws.transactions) + 1))
    assert [r["previous_hash"] for r in records] == ["", *(r["change_hash"] for r in records[:-1])]
    assert {r["declared_actor"] for r in records} == {"op"}
    # Lo propio del inquilino va entero en la última transacción.
    last = {entry["type"] for entry in json.loads(records[-1]["changes"])}
    assert "CoverageChange" not in last
    assert {"TenantRegistration", "TenantConfigChange", "GrantChange", "SpecPublication"} <= last


def test_a_change_that_does_not_fit_is_rejected_before_writing(aws: Aws) -> None:
    changes = tuple(GrantChange("acme", f"p{i}", None, ("session:read",)) for i in range(99))
    with pytest.raises(ValidationError):
        _repository().apply(ProvisioningChangeSet("op", "h", changes), expected_revision=0)
    assert aws.writes == 0


def test_two_simultaneous_onboardings_the_second_must_simulate_again(aws: Aws) -> None:
    repository = _repository()
    first = PlanTenantOnboarding(repository).execute(_command("acme"))
    second = PlanTenantOnboarding(repository).execute(_command("globex"))
    apply = ApplyProvisioningPlan(repository)
    apply.execute(first, confirmed_hash=first.plan_hash, actor="op")
    writes = aws.writes
    with pytest.raises(ConcurrencyError):
        apply.execute(second, confirmed_hash=second.plan_hash, actor="op")
    assert aws.writes == writes
    _onboard("globex")


def test_a_value_changed_outside_the_operation_is_not_overwritten(aws: Aws) -> None:
    _onboard()
    repository = _repository()
    config = repository.snapshot().tenants["acme"].config
    assert config is not None
    stale = TenantConfigChange("acme", {**config, "tier": "regulado"}, dict(config))
    writes = aws.writes
    with pytest.raises(ConcurrencyError):
        repository.apply(
            ProvisioningChangeSet("op", "h", (stale,)),
            expected_revision=repository.snapshot().revision,
        )
    assert aws.writes == writes


def test_a_previously_broken_global_spec_for_another_country_does_not_block(aws: Aws) -> None:
    _publish(spec_document(countries=("PY",)))
    repository = DynamoDbFlowSpecRepository(SETTINGS)
    document = spec_document(name="Corrupta", countries=("PY",), priority=1)
    repository.publish(document)
    (name,) = [key for key in aws.objects if key.startswith("GLOBAL:Corrupta")]
    aws.objects[name] = b"{}"
    _onboard(providers=_providers(("BO",)), spec_document=spec_document(countries=("BO",)))


def test_the_evaluator_agrees_with_the_real_resolution(aws: Aws) -> None:
    _publish(spec_document(countries=("*",)))
    _onboard("acme")
    partial = {c: p for c, p in PROVIDERS.items() if c is not Capability.OCR_DOCUMENT}
    _onboard(
        "globex",
        providers=_providers(("BO",), partial),
        spec_document=None,
    )
    # Dos specs globales empatadas y una corrupta, publicadas por fuera de la operación.
    repository = DynamoDbFlowSpecRepository(SETTINGS)
    repository.publish(spec_document(name="Tied", countries=("PY",)))
    repository.publish(spec_document(name="Zeta", countries=("PY",)))
    repository.publish(spec_document(name="Zzz", countries=("MX",), priority=500))
    (name,) = [key for key in aws.objects if key.startswith("GLOBAL:Zzz")]
    aws.objects[name] = b"{}"

    registry = load_flow_spec_registry(repository)
    capabilities = DynamoDbCapabilityRegistry(SETTINGS)
    seen: set[OutcomeKind] = set()
    for (tenant, key), outcome in evaluate(_repository().snapshot()).items():
        seen.add(outcome.kind)
        try:
            spec = registry.resolve(
                tenant_id=tenant,
                country=key.country,
                document_type=key.document_type,
                tier=key.tier,
            ).spec
        except NoApplicableFlowSpecError:
            assert outcome.kind is OutcomeKind.NO_FLOW, (tenant, key)
            continue
        except OnboardingError as exc:
            assert outcome.kind in {OutcomeKind.AMBIGUOUS, OutcomeKind.BROKEN}, (tenant, key)
            assert outcome.code == exc.code
            continue
        chains = {
            str(step.capability.capability): capabilities.resolve_provider(
                TenantId(tenant),
                step.capability.capability,
                country=key.country,
                document_type=key.document_type,
            )
            for step in spec.steps
        }
        missing = tuple(sorted(name for name, chain in chains.items() if not chain))
        assert outcome.missing == missing, (tenant, key)
        if not missing:
            assert outcome.kind is OutcomeKind.EXECUTABLE
            assert (outcome.spec_key, outcome.spec_version) == (spec.key, spec.version)
            assert dict(outcome.chains) == {
                name: tuple(f"{p.provider_id}@{p.version}" for p in chain)
                for name, chain in chains.items()
            }
    assert seen == set(OutcomeKind)


#: Nombres que romperían la clave del objeto, la de la cabecera o la salida.
_BAD_NAMES = (
    "Foo/Bar",
    "a#b#c",
    "salto\n",
    "Flujo\n",
    "a:b\t",
    " Flujo",
    "Flujo ",
    "",
    "x" * 129,
)


@pytest.mark.parametrize("name", _BAD_NAMES)
def test_a_name_the_runtime_would_never_see_is_invalid_input(aws: Aws, name: str) -> None:
    with pytest.raises(SpecValidationError):
        PlanTenantOnboarding(_repository()).execute(
            _command(spec_document=spec_document(name=name))
        )
    with pytest.raises(SpecValidationError):
        PlanGlobalPublication(_repository()).execute(spec_document(name=name))
    assert aws.writes == 0


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("metadata", "version"), "1.0.0\n"),
        (("resolution", "document_types"), ["PASAPORTE"]),
        (("resolution", "document_types"), ["PASSPORT", "PASAPORTE"]),
        (("resolution", "tiers"), []),
        (("resolution", "tiers"), ["IAL9"]),
        (("resolution", "countries"), ["BO\n"]),
        (("steps", 0, "provider"), "a\nb"),
        (("steps", 1, "fallback_provider"), [" a"]),
        (("steps", 1, "retries"), {"base_ms": "mucho"}),
    ],
)
def test_other_invalid_values_are_invalid_input(
    aws: Aws, path: tuple[Any, ...], value: object
) -> None:
    document = spec_document()
    target: Any = document
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    with pytest.raises(SpecValidationError):
        PlanTenantOnboarding(_repository()).execute(_command(spec_document=document))
    assert aws.writes == 0


@pytest.mark.parametrize(
    "name", ["ab", "A-1", "flujo_estandar", "Flujo estandar v2.1:MX", "x" * 128]
)
def test_limit_names_are_published_and_resolved_by_the_runtime(aws: Aws, name: str) -> None:
    _onboard(spec_document=spec_document(name=name))
    registry = load_flow_spec_registry(DynamoDbFlowSpecRepository(SETTINGS))
    resolved = registry.resolve(tenant_id="acme", country="BO", document_type="PASSPORT")
    assert resolved.spec.name == name
    assert not _onboard(spec_document=spec_document(name=name)).changes


# -- Propiedad: ningún plan aceptado empeora a otro inquilino --------------------

_COUNTRIES = ("BO", "MX", "PY", "*")
_EXTRA = {Capability.OCR_DOCUMENT: "tesseract_ocr"}


def _random_providers(rng: random.Random) -> tuple[ProviderRequest, ...]:
    pool = [(c, p) for c, p in [*PROVIDERS.items(), *_EXTRA.items()] if rng.random() < 0.9]
    countries = tuple(rng.sample(_COUNTRIES, rng.choice((1, 1, 2))))
    if rng.random() < 0.5:
        countries = ("*",)
    return tuple(ProviderRequest(c, p, "1.0.0", countries, ("*",)) for c, p in pool)


def _random_spec(rng: random.Random, scope: str) -> dict[str, Any]:
    document = spec_document(
        name=rng.choice(("Alfa", "Beta", "Gama")),
        version=f"1.{rng.randrange(4)}.0",
        countries=tuple(rng.sample(_COUNTRIES, rng.choice((1, 2)))),
        priority=rng.choice((10, 100)),
    )
    document["metadata"]["tenant"] = scope
    # La mayoría exige una capacidad menos, para que las que piden MRZ puedan empeorar a otro.
    return document if rng.random() < 0.3 else without_mrz(document)


def _random_operation(rng: random.Random) -> ProvisioningPlan:
    repository = _repository()
    if rng.random() < 0.4:
        return PlanGlobalPublication(repository).execute(_random_spec(rng, "GLOBAL"))
    tenant = rng.choice(TENANTS)
    providers = _random_providers(rng)
    replace = frozenset(p.capability for p in providers if rng.random() < 0.2)
    return PlanTenantOnboarding(repository).execute(
        _command(
            tenant,
            providers=providers,
            spec_document=_random_spec(rng, tenant) if rng.random() < 0.5 else None,
            replace_bindings=replace,
            reactivate_provider=rng.random() < 0.5,
            overwrite=rng.random() < 0.5,
        )
    )


def _blocking_for_others(before: Any, after: Any, tenant: str | None) -> list[Any]:
    return [i for i in compare(before, after) if i.blocking and i.tenant_id != tenant]


def test_no_accepted_plan_worsens_another_tenant_even_after_a_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accepted = cuts = blocked = 0
    for seed in range(25):
        rng = random.Random(seed)  # noqa: S311 - semilla fija, no es criptografía
        aws = install(monkeypatch)
        for tenant in TENANTS:
            aws.bind_client(f"{tenant}-req", tenant)
            aws.bind_client(f"{tenant}-rev", tenant)
        for _ in range(8):
            state = rng.getstate()
            plan = _random_operation(rng)
            if not plan.accepted:
                blocked += 1
                continue
            accepted += 1
            tenants = {
                c.tenant_id for c in plan.changes if isinstance(c, TenantConfigChange | GrantChange)
            }
            owner = next(iter(tenants), None)
            before = _repository().snapshot()
            saved = ({k: dict(v) for k, v in aws.tables.items()}, dict(aws.objects))
            # Un corte en cada escritura y, al final, la operación completa.
            offset = 0
            while True:
                aws.tables = {k: dict(v) for k, v in saved[0].items()}
                aws.objects = dict(saved[1])
                aws.cut_at = aws.writes + offset
                try:
                    ApplyProvisioningPlan(_repository()).execute(
                        plan, confirmed_hash=plan.plan_hash, actor="op"
                    )
                    finished = True
                except CutError:
                    finished = False
                    cuts += 1
                aws.cut_at = None
                current = _repository().snapshot()
                assert not _blocking_for_others(before, current, owner), (seed, state)
                if finished:
                    break
                offset += 1
    assert accepted > 20 and cuts > 20 and blocked > 20, (accepted, cuts, blocked)


def test_after_a_cut_a_new_simulation_shows_only_what_is_missing(aws: Aws) -> None:
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(_command())
    aws.cut_at = 2  # Spec subida y primer lote de catálogo escrito; falta la transacción final.
    with pytest.raises(CutError):
        ApplyProvisioningPlan(repository).execute(plan, confirmed_hash=plan.plan_hash, actor="op")
    aws.cut_at = None
    assert not DynamoDbConfigProvider(SETTINGS).is_tenant_active(TenantId("acme"))
    retry = _onboard()
    assert 0 < len(retry.changes) < len(plan.changes)
    assert DynamoDbConfigProvider(SETTINGS).is_tenant_active(TenantId("acme"))


def test_the_destination_name_is_shown_and_changes_the_hash(aws: Aws) -> None:
    def plan(name: str) -> ProvisioningPlan:
        settings = replace(SETTINGS, destination_name=name)
        repository = DynamoDbProvisioningRepository(settings)
        return PlanTenantOnboarding(repository).execute(_command())

    one, other = plan("cliente-a"), plan("cliente-b")
    assert one.destination.endswith(":cliente-a")
    assert one.plan_hash != other.plan_hash


# -- Bolivia: ningún corte puede dejar la delegación -----------------------------


def _delegating_acme() -> None:
    """`acme` con `MIDDLEWARE`, cobertura en México y el flujo global para cualquier país."""
    _publish(spec_document(countries=("*",)))
    _onboard(
        config={"decision_issuer": "MIDDLEWARE"},
        providers=_providers(("MX",)),
        spec_document=None,
    )


def _delegates_in_bolivia() -> bool:
    snapshot = _repository().snapshot()
    stored = snapshot.tenants["acme"].config or {}
    if stored.get("decision_issuer") != "MIDDLEWARE":
        return False
    registry = load_flow_spec_registry(DynamoDbFlowSpecRepository(SETTINGS))
    spec = registry.resolve(tenant_id="acme", country="BO", document_type="PASSPORT").spec
    keys = [ResolutionKey("BO", "PASSPORT", tier) for tier in spec.resolution.tiers]
    outcomes = evaluate(snapshot, keys=keys, tenants=["acme"])
    return any(outcome.kind is OutcomeKind.EXECUTABLE for outcome in outcomes.values())


def _bolivia_command(**config: Any) -> OnboardingCommand:
    return _command(
        config=config, providers=_providers(("BO",)), spec_document=None, overwrite=True
    )


@pytest.mark.parametrize("cut", range(3))
def test_no_cut_can_leave_a_delegating_tenant_executable_in_bolivia(aws: Aws, cut: int) -> None:
    _delegating_acme()
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(
        _bolivia_command(decision_issuer="SIGNALS_ONLY")
    )
    assert any("se corta" in reason for reason in plan.blockers)
    writes = aws.writes
    aws.cut_at = writes + cut
    with pytest.raises(DomainError):
        ApplyProvisioningPlan(repository).execute(plan, confirmed_hash=plan.plan_hash, actor="op")
    aws.cut_at = None
    assert aws.writes == writes
    assert not _delegates_in_bolivia()


@pytest.mark.parametrize("cut", range(3))
def test_changing_the_issuer_first_allows_bolivia_with_any_cut(aws: Aws, cut: int) -> None:
    _delegating_acme()
    _onboard(
        config={"decision_issuer": "SIGNALS_ONLY"},
        providers=(),
        spec_document=None,
        overwrite=True,
    )
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(_bolivia_command())
    assert plan.accepted, plan.blockers
    aws.cut_at = aws.writes + cut
    with contextlib.suppress(CutError):
        ApplyProvisioningPlan(repository).execute(plan, confirmed_hash=plan.plan_hash, actor="op")
    aws.cut_at = None
    assert not _delegates_in_bolivia()


def test_a_state_left_by_a_cut_is_not_consolidated_by_the_next_request(aws: Aws) -> None:
    _delegating_acme()
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(
        _bolivia_command(decision_issuer="SIGNALS_ONLY")
    )
    # Lo que dejaba el corte: el catálogo escrito y el emisor sin cambiar.
    coverage = tuple(c for c in plan.changes if isinstance(c, CoverageChange))
    repository.apply(
        ProvisioningChangeSet("op", plan.plan_hash, coverage), expected_revision=plan.revision
    )
    assert _delegates_in_bolivia()

    again = PlanTenantOnboarding(repository).execute(_bolivia_command())
    assert any(reason.startswith("Bolivia") for reason in again.blockers)
    unrelated = PlanTenantOnboarding(repository).execute(_command("globex"))
    assert unrelated.accepted, unrelated.blockers
    _onboard(
        config={"decision_issuer": "SIGNALS_ONLY"},
        providers=(),
        spec_document=None,
        overwrite=True,
    )
    assert not _delegates_in_bolivia()


def test_an_acknowledgement_without_changes_is_rejected(aws: Aws) -> None:
    _onboard()
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(_command())
    assert not plan.changes
    with pytest.raises(ValidationError):
        ApplyProvisioningPlan(repository).execute(
            plan, confirmed_hash=plan.plan_hash, actor="op", acknowledge_chain_break="motivo"
        )
