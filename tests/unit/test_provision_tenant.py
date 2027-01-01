"""Alta de inquilino y publicación global: qué se bloquea y qué se informa."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from provisioning_support import (
    PROVIDERS,
    rows,
    snapshot,
    spec_document,
    tenant_record,
    without_mrz,
)

from onboarding_generico.application.provision_tenant import (
    DELEGATION_WARNING,
    ApplyProvisioningPlan,
    OnboardingCommand,
    PlanGlobalPublication,
    PlanTenantOnboarding,
    PlanTenantSuspension,
    ProviderRequest,
    ProvisioningPlan,
    parse_providers,
)
from onboarding_generico.domain.enums import Capability
from onboarding_generico.domain.retention import RetentionPolicy
from onboarding_generico.domain.tenancy import (
    DEFAULT_TENANT_CONFIG,
    REQUESTER_ACTIONS,
    REVIEWER_ACTIONS,
)
from onboarding_generico.errors import (
    ConcurrencyError,
    DomainError,
    SpecValidationError,
    ValidationError,
)
from onboarding_generico.ports.config_port import ConfigProvider
from onboarding_generico.ports.provisioning import (
    BindingChange,
    CoverageChange,
    GrantChange,
    HistoryReport,
    ProvisioningChangeSet,
    ProvisioningRepository,
    ProvisioningSnapshot,
    SpecPublication,
    TenantConfigChange,
    TenantRegistration,
)

CLIENTS = {"req": "acme", "rev": "acme", "ajeno": "globex"}


class _Stub(ProvisioningRepository):
    def verify_history(self) -> HistoryReport:
        return HistoryReport("stub", 0, 0)

    def __init__(self, state: ProvisioningSnapshot) -> None:
        self.state = state
        self.applied: list[tuple[ProvisioningChangeSet, int]] = []

    def snapshot(self) -> ProvisioningSnapshot:
        return self.state

    def apply(self, changes: ProvisioningChangeSet, *, expected_revision: int) -> int:
        self.applied.append((changes, expected_revision))
        return expected_revision + 1


def _providers(**countries: list[str]) -> tuple[ProviderRequest, ...]:
    return tuple(
        ProviderRequest(c, p, "1.0.0", tuple(countries.get("only", ["*"])), ("*",))
        for c, p in PROVIDERS.items()
    )


def _command(**overrides: Any) -> OnboardingCommand:
    values: dict[str, Any] = {
        "tenant_id": "acme",
        "requester_client": "req",
        "reviewer_client": "rev",
        "providers": _providers(),
        "spec_document": spec_document(name="Acme"),
    }
    return OnboardingCommand(**{**values, **overrides})


def _state(*tenants: Any, specs: Any = (), coverage: Any = ()) -> ProvisioningSnapshot:
    return replace(snapshot(*tenants, specs=specs, coverage=coverage), client_tenants=CLIENTS)


def _plan(state: ProvisioningSnapshot, **overrides: Any) -> ProvisioningPlan:
    return PlanTenantOnboarding(_Stub(state)).execute(_command(**overrides))


def _kinds(plan: ProvisioningPlan) -> set[type]:
    return {type(change) for change in plan.changes}


def test_a_new_tenant_gets_everything_and_planning_writes_nothing() -> None:
    repository = _Stub(_state())
    plan = PlanTenantOnboarding(repository).execute(_command())
    assert plan.accepted, plan.blockers
    assert not repository.applied
    assert _kinds(plan) == {
        TenantConfigChange,
        TenantRegistration,
        GrantChange,
        BindingChange,
        CoverageChange,
        SpecPublication,
    }
    grants = {c.principal: set(c.after) for c in plan.changes if isinstance(c, GrantChange)}
    assert grants == {
        "req": REQUESTER_ACTIONS,
        "rev": REVIEWER_ACTIONS,
        "svc-gdpr": {"tenant:purge"},
    }
    (publication,) = [c for c in plan.changes if isinstance(c, SpecPublication)]
    assert publication.key == "acme:Acme"
    assert any("GLOBAL -> acme" in note for note in plan.notes)
    assert plan.effective_thresholds == DEFAULT_TENANT_CONFIG["thresholds"]


def test_an_unknown_or_foreign_client_blocks() -> None:
    assert not _plan(_state(), requester_client="nadie").accepted
    assert not _plan(_state(), reviewer_client="ajeno").accepted


def test_one_client_for_both_roles_needs_the_explicit_option() -> None:
    assert not _plan(_state(), reviewer_client="req").accepted
    plan = _plan(_state(), reviewer_client="req", allow_dual_role=True)
    assert plan.accepted, plan.blockers
    (grant,) = [c for c in plan.changes if isinstance(c, GrantChange) and c.principal == "req"]
    assert set(grant.after) == REQUESTER_ACTIONS | REVIEWER_ACTIONS


def test_rotating_a_client_shows_the_old_grants_and_revokes_them_only_on_request() -> None:
    old = tuple(sorted(REQUESTER_ACTIONS | REVIEWER_ACTIONS))
    record = replace(tenant_record("acme"), grants={"viejo": old, "ya-revocado": ()})
    kept = _plan(_state(record))
    assert kept.accepted, kept.blockers
    assert any(note.startswith("ATENCIÓN: 'viejo'") for note in kept.notes)
    assert not any("ya-revocado" in note for note in kept.notes)
    touched = {c.principal for c in kept.changes if isinstance(c, GrantChange)}
    assert "viejo" not in touched
    revoked = _plan(_state(record), revoke_unlisted=True)
    assert revoked.accepted, revoked.blockers
    (change,) = [c for c in revoked.changes if isinstance(c, GrantChange) and c.before]
    assert (change.principal, change.before, change.after) == ("viejo", old, ())


def test_a_suspended_tenant_stays_suspended_unless_reactivated() -> None:
    state = _state(tenant_record("acme", active=False))
    kept = _plan(state, providers=(), spec_document=None)
    assert kept.accepted
    assert TenantConfigChange not in _kinds(kept)
    assert any("suspendido" in note for note in kept.notes)
    woken = _plan(state, providers=(), spec_document=None, reactivate=True)
    assert woken.accepted, woken.blockers
    (change,) = [c for c in woken.changes if isinstance(c, TenantConfigChange)]
    assert change.after["active"] is True


def test_changing_a_stored_value_needs_overwrite() -> None:
    state = _state(tenant_record("acme"))
    config = {"thresholds": {"liveness_min": 0.95}}
    plan = _plan(state, config=config)
    assert not plan.accepted
    assert plan.effective_thresholds["liveness_min"] == 0.95
    assert plan.effective_thresholds["face_match_min"] == 0.82
    assert _plan(state, config=config, overwrite=True).accepted


def test_an_inactive_provider_is_not_reactivated_without_the_option() -> None:
    ocr = Capability.OCR_DOCUMENT
    coverage = rows(active=False, providers={ocr: PROVIDERS[ocr]})
    plan = _plan(_state(coverage=coverage))
    assert not plan.accepted
    woken = _plan(_state(coverage=coverage), reactivate_provider=True)
    assert woken.accepted, woken.blockers
    assert any(
        isinstance(c, CoverageChange) and c.before is not None and c.after.active
        for c in woken.changes
    )


def test_bindings_are_additive_and_replacing_one_is_checked_in_every_country() -> None:
    ocr = Capability.OCR_DOCUMENT
    other = rows(providers={ocr: "tesseract_ocr"}, countries=("MX",))
    state = _state(
        tenant_record("acme"),
        specs=(spec_document(),),
        coverage=rows() + other,
    )
    extra = (ProviderRequest(ocr, "tesseract_ocr", "1.0.0", ("MX",), ("*",)),)
    added = _plan(state, providers=extra, spec_document=None)
    assert added.accepted, added.blockers
    (binding,) = [c for c in added.changes if isinstance(c, BindingChange)]
    assert binding.after.chain == ("textract_ocr", "tesseract_ocr")
    replaced = _plan(state, providers=extra, spec_document=None, replace_bindings=frozenset({ocr}))
    assert not replaced.accepted
    assert any(reason.startswith("acme BO/") for reason in replaced.blockers)
    assert not any(reason.startswith("acme MX/") for reason in replaced.blockers)


def test_the_requested_spec_must_be_executable() -> None:
    plan = _plan(_state(), providers=())
    assert not plan.accepted
    assert any("no es ejecutable" in reason for reason in plan.blockers)


@pytest.mark.parametrize(
    "resolution",
    [
        {"document_types": ["PASAPORTE"]},
        {"document_types": ["PASSPORT", "PASAPORTE"]},
        {"tiers": []},
    ],
)
def test_a_requested_spec_that_matches_nothing_is_never_accepted(
    resolution: dict[str, list[str]],
) -> None:
    document = spec_document(name="Acme")
    document["resolution"].update(resolution)
    with pytest.raises(SpecValidationError):
        _plan(_state(), spec_document=document)


def test_bolivia_never_delegates_the_decision() -> None:
    plan = _plan(_state(), config={"decision_issuer": "MIDDLEWARE"})
    assert any("Bolivia" in reason for reason in plan.blockers)


def _delegating(**countries: Any) -> ProvisioningSnapshot:
    """Un inquilino `MIDDLEWARE` que hoy solo opera en México."""
    record = tenant_record("acme")
    config = {**(record.config or {}), "decision_issuer": "MIDDLEWARE"}
    return _state(
        replace(record, config=config),
        specs=(spec_document(countries=("MX",)),),
        coverage=rows(countries=("*",)),
    )


def _bolivia(plan: ProvisioningPlan) -> bool:
    return any(
        reason.startswith("Bolivia") and reason.endswith(": acme") for reason in plan.blockers
    )


def test_bolivia_is_blocked_with_wildcard_providers_and_spec() -> None:
    plan = _plan(
        _state(),
        config={"decision_issuer": "MIDDLEWARE"},
        spec_document=spec_document(name="Acme", countries=("*",)),
    )
    assert _bolivia(plan)


def test_bolivia_is_blocked_when_only_the_issuer_changes() -> None:
    state = _state(tenant_record("acme"), specs=(spec_document(),), coverage=rows())
    plan = _plan(
        state,
        config={"decision_issuer": "MIDDLEWARE"},
        providers=(),
        spec_document=None,
        overwrite=True,
    )
    assert _bolivia(plan)


def test_bolivia_is_blocked_when_a_global_publication_reaches_it() -> None:
    state = _delegating()
    harmless = PlanGlobalPublication(_Stub(state)).execute(spec_document(version="1.1.0"))
    assert _bolivia(harmless)  # la versión nueva declara BO y MX
    only_mx = spec_document(version="1.1.0", countries=("MX",))
    assert PlanGlobalPublication(_Stub(state)).execute(only_mx).accepted
    bolivia = spec_document(name="Bolivia", countries=("BO",))
    assert _bolivia(PlanGlobalPublication(_Stub(state)).execute(bolivia))


def _already_delegating(*, active: bool = True, jurisdiction: str = "MX") -> ProvisioningSnapshot:
    """Un inquilino ajeno que ya delegaba en Bolivia antes del plan."""
    record = tenant_record("globex")
    config = {
        **(record.config or {}),
        "decision_issuer": "MIDDLEWARE",
        "active": active,
        "jurisdiction": jurisdiction,
    }
    return _state(replace(record, config=config), specs=(spec_document(),), coverage=rows())


def _warned(plan: ProvisioningPlan, name: str) -> bool:
    return any(note.startswith(f"{DELEGATION_WARNING}'{name}'") for note in plan.notes)


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("jurisdiction", ["MX", "BO"])
def test_an_existing_delegation_in_bolivia_warns_and_does_not_block_others(
    active: bool, jurisdiction: str
) -> None:
    state = _already_delegating(active=active, jurisdiction=jurisdiction)
    onboarding = _plan(state, providers=())
    publication = PlanGlobalPublication(_Stub(state)).execute(spec_document(version="1.1.0"))
    for plan in (onboarding, publication):
        assert not any(reason.startswith("Bolivia") for reason in plan.blockers)
        assert _warned(plan, "globex")


def test_reactivating_a_tenant_that_delegates_in_bolivia_is_blocked() -> None:
    record = tenant_record("acme")
    config = {**(record.config or {}), "decision_issuer": "MIDDLEWARE", "active": False}
    state = _state(replace(record, config=config), specs=(spec_document(),), coverage=rows())
    assert _bolivia(_plan(state, providers=(), spec_document=None, reactivate=True))
    unrelated = PlanGlobalPublication(_Stub(state)).execute(spec_document(version="1.1.0"))
    assert not _bolivia(unrelated)
    assert _warned(unrelated, "acme")


@pytest.mark.parametrize(
    "request_",
    [
        {"providers": (), "spec_document": None},
        {"spec_document": None},
        {"providers": ()},
    ],
    ids=["only-clients", "coverage-and-bindings", "spec"],
)
def test_a_request_for_a_tenant_in_the_prohibited_state_must_resolve_it(
    request_: dict[str, Any],
) -> None:
    record = tenant_record("acme")
    config = {**(record.config or {}), "decision_issuer": "MIDDLEWARE"}
    state = _state(replace(record, config=config), specs=(spec_document(),), coverage=rows())
    assert _bolivia(_plan(state, **request_))
    resolved = _plan(state, config={"decision_issuer": "SIGNALS_ONLY"}, overwrite=True, **request_)
    assert not _bolivia(resolved)


def test_widening_an_existing_delegation_to_more_keys_is_blocked() -> None:
    state = _already_delegating()
    wider = spec_document(version="1.1.0", document_types=("PASSPORT", "CI_BO"))
    plan = PlanGlobalPublication(_Stub(state)).execute(wider)
    assert any(reason.endswith(": globex") for reason in plan.blockers)


def test_invalid_input_is_rejected() -> None:
    for config in ({"active": False}, {"tier": "oro"}, {"thresholds": {"liveness_min": "1"}}):
        with pytest.raises(ValidationError):
            _plan(_state(), config=config)
    with pytest.raises(ValidationError):
        _plan(_state(), spec_document=spec_document(tenant="globex"))
    with pytest.raises(SpecValidationError):
        _plan(_state(), spec_document={"metadata": {}})
    with pytest.raises(ValidationError):
        parse_providers([{"capability": "ocr.document.v1", "provider_id": "a#b"}])


@pytest.mark.parametrize(
    "thresholds",
    [
        {"liveness_min": float("nan")},
        {"liveness_min": float("inf")},
        {"liveness_min": 1.5},
        {"liveness_min": -0.1},
        {"liveness": 0.9},
    ],
)
def test_invalid_thresholds_are_rejected(thresholds: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        _plan(_state(), config={"thresholds": thresholds})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("tier", None),
        ("tier", 1),
        ("decision_issuer", None),
        ("decision_issuer", ["MIDDLEWARE"]),
        ("jurisdiction", None),
        ("jurisdiction", {"BO": 1}),
        ("thresholds", None),
        ("thresholds", {"liveness_min": None}),
        ("retention", None),
    ],
)
def test_a_null_or_mistyped_configuration_value_is_invalid_input(name: str, value: object) -> None:
    with pytest.raises(ValidationError):
        _plan(_state(), config={name: value})


@pytest.mark.parametrize(
    "retention",
    [
        {"contacto": "Persona Ficticia"},
        {"Persona Ficticia": 1},
        {"inherits_from": "Persona Ficticia"},
        {"min_years": "5"},
        {"min_years": True},
        {"min_years": 12_345_678},
    ],
)
def test_retention_cannot_carry_free_text(retention: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as failure:
        _plan(_state(), config={"retention": retention})
    assert "Ficticia" not in str(failure.value)


def test_the_default_retention_is_accepted_as_input() -> None:
    assert _plan(_state(), config={"retention": DEFAULT_TENANT_CONFIG["retention"]}).accepted


def test_two_versions_of_a_provider_in_one_request_are_rejected() -> None:
    ocr = Capability.OCR_DOCUMENT
    twice = tuple(
        ProviderRequest(ocr, "textract_ocr", version, ("*",), ("*",))
        for version in ("1.0.0", "2.0.0")
    )
    with pytest.raises(ValidationError):
        _plan(_state(), providers=twice)


def test_publishing_a_lower_version_warns_that_it_is_inert() -> None:
    state = _state(specs=(spec_document(version="2.0.0"),), coverage=rows())
    plan = PlanGlobalPublication(_Stub(state)).execute(spec_document(version="1.0.0"))
    assert any("queda inerte" in note for note in plan.notes)


def test_a_published_version_is_immutable() -> None:
    state = _state(specs=(spec_document(name="Acme", tenant="acme"),))
    same = _plan(state)
    assert same.accepted, same.blockers
    assert SpecPublication not in _kinds(same)
    changed = spec_document(name="Acme", priority=7)
    assert not _plan(state, spec_document=changed).accepted


def test_the_hash_is_stable_and_apply_requires_it() -> None:
    repository = _Stub(_state())
    planner = PlanTenantOnboarding(repository)
    plan = planner.execute(_command())
    assert planner.execute(_command()).plan_hash == plan.plan_hash
    apply = ApplyProvisioningPlan(repository)
    with pytest.raises(ConcurrencyError):
        apply.execute(plan, confirmed_hash="0" * 64, actor="operador")
    with pytest.raises(ValidationError):
        apply.execute(plan, confirmed_hash=plan.plan_hash, actor=" ")
    repository.state = replace(repository.state, revision=1)
    with pytest.raises(ConcurrencyError):
        apply.execute(planner.execute(_command()), confirmed_hash=plan.plan_hash, actor="op")
    blocked = planner.execute(_command(requester_client="nadie"))
    with pytest.raises(DomainError):
        apply.execute(blocked, confirmed_hash=blocked.plan_hash, actor="op")
    assert not repository.applied


def test_a_global_publication_shows_the_change_for_another_tenant() -> None:
    state = _state(tenant_record("globex"), specs=(spec_document(),), coverage=rows())
    plan = PlanGlobalPublication(_Stub(state)).execute(spec_document(version="1.1.0"))
    assert plan.accepted, plan.blockers
    changed = [i for i in plan.impacts if i.tenant_id == "globex"]
    assert changed
    assert {(i.before.spec_version, i.after.spec_version) for i in changed} == {("1.0.0", "1.1.0")}


def test_a_global_publication_that_breaks_an_unlisted_tenant_blocks() -> None:
    partial = {c: p for c, p in PROVIDERS.items() if c is not Capability.MRZ_PARSE}
    unlisted = tenant_record("globex", registered=False, providers=partial)
    state = _state(unlisted, specs=(without_mrz(spec_document()),), coverage=rows())
    tied = PlanGlobalPublication(_Stub(state)).execute(spec_document(name="Tied"))
    assert not tied.accepted
    assert any(note.startswith("globex tiene configuración") for note in tied.notes)
    stronger = spec_document(name="Signals", priority=200)
    missing = PlanGlobalPublication(_Stub(state)).execute(stronger)
    assert any(reason.startswith("globex ") for reason in missing.blockers)
    assert not any(reason.startswith("especificación inválida") for reason in missing.blockers)


def test_only_a_global_document_can_be_published_globally() -> None:
    with pytest.raises(ValidationError):
        PlanGlobalPublication(_Stub(_state())).execute(spec_document(tenant="acme"))


@pytest.mark.parametrize("jurisdiction", ["bo", " BO "])
def test_a_stored_delegation_in_bolivia_is_detected_in_any_spelling(jurisdiction: str) -> None:
    """Sin proveedores que la hagan ejecutable, basta la jurisdicción declarada."""
    record = tenant_record("globex", providers={})
    config = {
        **(record.config or {}),
        "decision_issuer": "MIDDLEWARE",
        "jurisdiction": jurisdiction,
    }
    state = _state(replace(record, config=config), specs=(spec_document(),), coverage=rows())
    assert _warned(_plan(state, providers=()), "globex")


# -- Retención legal ---------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"jurisdiction": "AR"},
        {"jurisdiction": "AR", "retention": {"regulated_entity": False}},
        {"retention": {"kyc_file_years": 12}},
        {"retention": {"min_years": 12}},
        {"jurisdiction": "DE", "retention": {"kyc_file_retention_days": 3654}},
        {"retention": {"regulated_entity": "false"}},
    ],
)
def test_onboarding_rejects_an_unusable_retention(config: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _plan(_state(), config=config)


@pytest.mark.parametrize(
    "config",
    [
        {"jurisdiction": "ES"},
        {"jurisdiction": "AR", "retention": {"kyc_file_retention_days": 3653}},
        {"jurisdiction": "PY", "retention": {"kyc_file_retention_days": 3653}},
        {"retention": {"regulated_entity": False}},
    ],
)
def test_onboarding_admits_the_fields_of_the_retention_rule(config: dict[str, Any]) -> None:
    plan = _plan(_state(), config=config)

    change = next(c for c in plan.changes if isinstance(c, TenantConfigChange))
    assert change.after["jurisdiction"] == config.get("jurisdiction", "MX")
    assert RetentionPolicy.from_config(change.after)


def test_the_merchant_api_cannot_write_the_tenant_configuration() -> None:
    """La excepción de retención solo la fija quien opera el alta."""
    handlers = Path(__file__).resolve().parents[2] / "src" / "onboarding_generico" / "handlers"
    writers = ("provision_tenant", "build_provisioning", "put_tenant_config", "register_tenant")
    for source in handlers.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert not [name for name in writers if name in text], source.name
    assert not {name for name in dir(ConfigProvider) if name.startswith(("put", "set", "register"))}


def _suspend(state: ProvisioningSnapshot, repository: _Stub | None = None) -> ProvisioningPlan:
    return PlanTenantSuspension(repository or _Stub(state)).execute(
        "acme", requester_client="req", reviewer_client="rev"
    )


def _config_after(plan: ProvisioningPlan) -> Any:
    (change,) = [c for c in plan.changes if isinstance(c, TenantConfigChange)]
    return change.after


def test_suspending_has_a_stable_hash_between_simulation_and_apply() -> None:
    repository = _Stub(replace(_state(tenant_record("acme")), revision=7))

    simulated = _suspend(repository.state, repository)
    recomputed = _suspend(repository.state, repository)

    assert simulated.plan_hash == recomputed.plan_hash and simulated.accepted
    config = _config_after(simulated)
    assert config["active"] is False and config["suspension_id"] == "r7"
    ApplyProvisioningPlan(repository).execute(
        recomputed, confirmed_hash=simulated.plan_hash, actor="operador"
    )
    assert len(repository.applied) == 1


def test_suspending_twice_keeps_the_suspension_and_an_unknown_tenant_is_blocked() -> None:
    record = tenant_record("acme")
    config = {**(record.config or {}), "active": False, "suspension_id": "r3"}

    again = _suspend(_state(replace(record, config=config)))

    assert again.accepted and not again.changes
    assert not _suspend(_state()).accepted


def test_onboarding_a_suspended_tenant_renews_the_suspension_and_reactivating_drops_it() -> None:
    record = tenant_record("acme")
    config = {**(record.config or {}), "active": False, "suspension_id": "r3"}
    state = replace(_state(replace(record, config=config)), revision=9)

    kept = _plan(state, providers=(), spec_document=None)
    woken = _plan(state, providers=(), spec_document=None, reactivate=True)

    assert kept.accepted and _config_after(kept)["suspension_id"] == "r9"
    assert woken.accepted and "suspension_id" not in _config_after(woken)
    assert _config_after(woken)["active"] is True


def test_the_mrz_requirement_is_on_by_default_and_a_merchant_can_turn_it_off() -> None:
    assert _plan(_state()).effective_thresholds["require_mrz"] is True
    plan = _plan(_state(), config={"thresholds": {"require_mrz": False}})
    assert plan.accepted, plan.blockers
    assert plan.effective_thresholds["require_mrz"] is False


@pytest.mark.parametrize(
    "thresholds",
    [
        {"require_mrz": 0},
        {"require_mrz": 0.5},
        {"require_mrz": "false"},
        {"require_mrz": None},
        {"liveness_min": True},
    ],
)
def test_the_mrz_requirement_only_admits_a_boolean(thresholds: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _plan(_state(), config={"thresholds": thresholds})
