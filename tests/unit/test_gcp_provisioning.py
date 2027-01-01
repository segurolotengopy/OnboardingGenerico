"""Adaptador de Google del plano de control: idas y vueltas, atomicidad, cadena y catálogo."""

from __future__ import annotations

import copy
import importlib.util
import json
import random
import re
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from gcp_firestore_fake import AlreadyExists
from gcp_provisioning_fake import CutError, ProvisioningFirestore
from provisioning_aws_fake import install as install_aws
from provisioning_support import PROVIDERS, spec_document

from onboarding_generico.adapters.aws.persistence import DynamoDbCapabilityRegistry
from onboarding_generico.adapters.aws.provisioning import DynamoDbProvisioningRepository
from onboarding_generico.adapters.gcp import persistence, provisioning, tenant_config
from onboarding_generico.adapters.gcp.identity import GoogleTokenVerifier
from onboarding_generico.adapters.provisioning_common import record_digest
from onboarding_generico.application.provision_tenant import (
    ApplyProvisioningPlan,
    OnboardingCommand,
    PlanGlobalPublication,
    PlanTenantOnboarding,
    ProviderRequest,
    ProvisioningPlan,
)
from onboarding_generico.application.provisioning_impact import OutcomeKind, compare, evaluate
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.spec_loading import load_published_specs
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import Capability, DecisionIssuer
from onboarding_generico.domain.value_objects import ProviderRef, TenantId
from onboarding_generico.errors import (
    AmbiguousFlowSpecError,
    ConcurrencyError,
    DomainError,
    IntegrityError,
    NoApplicableFlowSpecError,
    OnboardingError,
    SpecValidationError,
    TenantIsolationError,
    ValidationError,
)
from onboarding_generico.ports.provisioning import (
    BindingChange,
    CoverageChange,
    GrantChange,
    ProviderBinding,
    ProvisioningChangeSet,
    TenantConfigChange,
)

SETTINGS = Settings(
    cloud_provider="gcp", gcp_project="proj", firestore_platform_database="plataforma"
)
TENANTS = ("acme", "globex", "initech")
ACME = TenantId("acme")


def _bind_client(db: ProvisioningFirestore, client: str, tenant: str) -> None:
    """El documento que escribe Terraform para el mapa `sub`→inquilino."""
    db.docs[f"platform_config/google:clients:{client}:tenant_id"] = {"value": tenant}


def _install(monkeypatch: pytest.MonkeyPatch) -> ProvisioningFirestore:
    fake = ProvisioningFirestore()

    def client(project: str, database: str = "(default)") -> ProvisioningFirestore:
        # El alta y los lectores de plataforma nunca piden la base de operación.
        assert database == SETTINGS.firestore_platform_database, database
        return fake

    for module in (persistence, provisioning, tenant_config):
        monkeypatch.setattr(module, "firestore_client", client)
    monkeypatch.setattr(
        provisioning, "firestore_transactional", lambda fn: lambda tx: fake.run(fn, tx)
    )
    for tenant in TENANTS:
        _bind_client(fake, f"{tenant}-req", tenant)
        _bind_client(fake, f"{tenant}-rev", tenant)
    return fake


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> ProvisioningFirestore:
    return _install(monkeypatch)


def _repository() -> provisioning.FirestoreProvisioningRepository:
    return provisioning.FirestoreProvisioningRepository(SETTINGS)


def _providers(
    countries: tuple[str, ...] = ("*",),
    document_types: tuple[str, ...] = ("*",),
    providers: dict[Capability, str] = PROVIDERS,
    version: str = "1.0.0",
) -> tuple[ProviderRequest, ...]:
    return tuple(
        ProviderRequest(c, p, version, countries, document_types) for c, p in providers.items()
    )


def _command(tenant: str = "acme", **overrides: Any) -> OnboardingCommand:
    values: dict[str, Any] = {
        "tenant_id": tenant,
        "requester_client": f"{tenant}-req",
        "reviewer_client": f"{tenant}-rev",
        "providers": _providers(),
        "spec_document": spec_document(name=f"Flow-{tenant}"),
    }
    return OnboardingCommand(**{**values, **overrides})


def _apply(plan: ProvisioningPlan, acknowledge: str | None = None) -> int:
    return ApplyProvisioningPlan(_repository()).execute(
        plan, confirmed_hash=plan.plan_hash, actor="op", acknowledge_chain_break=acknowledge
    )


def _plan(tenant: str = "acme", **overrides: Any) -> ProvisioningPlan:
    plan = PlanTenantOnboarding(_repository()).execute(_command(tenant, **overrides))
    assert plan.accepted, plan.blockers
    return plan


def _onboard(tenant: str = "acme", **overrides: Any) -> ProvisioningPlan:
    plan = _plan(tenant, **overrides)
    _apply(plan)
    return plan


def _publish(document: dict[str, Any]) -> None:
    plan = PlanGlobalPublication(_repository()).execute(document)
    assert plan.accepted, plan.blockers
    _apply(plan)


# -- Idas y vueltas con los lectores reales --------------------------------------


def test_config_and_grants_are_read_back_by_the_runtime(db: ProvisioningFirestore) -> None:
    _onboard(config={"jurisdiction": "BO", "thresholds": {"liveness_min": 0.5}})
    config = tenant_config.FirestoreConfigProvider(SETTINGS)
    assert config.is_tenant_active(ACME)
    assert config.get_tenant_config(ACME)["jurisdiction"] == "BO"
    assert config.get_thresholds(ACME)["liveness_min"] == 0.5
    authorization = tenant_config.FirestoreAuthorizationProvider(SETTINGS)
    assert authorization.authorize("acme-req", ACME, "session:create")
    assert not authorization.authorize("acme-req", ACME, "review:resolve")
    assert authorization.authorize("acme-rev", ACME, "review:resolve")
    assert authorization.authorize("svc-gdpr", ACME, "tenant:purge")
    assert db.docs["platform_tenants/acme"] == {"tenant_id": "acme"}


def test_the_catalog_and_the_bindings_are_read_back_by_the_runtime(
    db: ProvisioningFirestore,
) -> None:
    _onboard(providers=_providers(("BO", "MX")))
    registry = persistence.FirestoreCapabilityRegistry(SETTINGS)
    assert set(registry.tenant_capabilities(ACME)) == set(PROVIDERS)
    for capability, provider in PROVIDERS.items():
        (resolved,) = registry.resolve_provider(
            ACME, capability, country="BO", document_type="PASSPORT"
        )
        assert (resolved.provider_id, resolved.version) == (provider, "1.0.0")
        assert registry.is_active(capability, provider)
        assert not registry.resolve_provider(
            ACME, capability, country="PY", document_type="PASSPORT"
        )


def test_published_specs_are_read_back_by_the_runtime(db: ProvisioningFirestore) -> None:
    document = spec_document(name="Flow-acme")
    _onboard(spec_document=document)
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    (entry,) = tuple(specs.published())
    assert specs.get_version(entry.key, entry.version) == entry.load()
    assert specs.list_versions(entry.key) == ("1.0.0",)
    assert FlowSpec.parse(entry.load()).tenant == "acme"
    resolved = load_published_specs(specs.published()).resolve(
        tenant_id="acme", country="BO", document_type="PASSPORT"
    )
    assert resolved.spec.name == "Flow-acme"


def test_the_client_map_and_the_grants_use_the_same_subject(db: ProvisioningFirestore) -> None:
    _bind_client(db, "117000000000000000001", "acme")
    _onboard(requester_client="117000000000000000001")
    verifier = GoogleTokenVerifier(
        issuer="https://accounts.google.com",
        audience="aud",
        jwks_uri="https://www.googleapis.com/oauth2/v3/certs",
        config=tenant_config.FirestoreConfigProvider(SETTINGS),
    )
    identity = verifier._identity(
        {"aud": "aud", "exp": 60, "iat": 0, "sub": "117000000000000000001"}
    )
    assert identity.tenant_id == ACME
    assert tenant_config.FirestoreAuthorizationProvider(SETTINGS).authorize(
        identity.principal, identity.tenant_id, "session:create"
    )
    assert _repository().snapshot().client_tenants["117000000000000000001"] == "acme"


# -- Planificar, aplicar, repetir ------------------------------------------------


def test_simulating_writes_nothing(db: ProvisioningFirestore) -> None:
    before = copy.deepcopy(db.docs)
    PlanTenantOnboarding(_repository()).execute(_command())
    PlanGlobalPublication(_repository()).execute(spec_document())
    assert db.docs == before
    assert not db.commits


def test_a_different_hash_writes_nothing(db: ProvisioningFirestore) -> None:
    plan = _plan()
    with pytest.raises(ConcurrencyError):
        ApplyProvisioningPlan(_repository()).execute(plan, confirmed_hash="0" * 64, actor="op")
    assert not db.commits


def test_turning_off_the_mrz_requirement_is_recorded_and_read_back(
    db: ProvisioningFirestore,
) -> None:
    _onboard()
    _onboard(config={"thresholds": {"require_mrz": False}}, overwrite=True)
    record = db.docs["platform_provisioning_changes/0000000002"]
    (entry,) = [e for e in json.loads(record["changes"]) if e["type"] == "TenantConfigChange"]
    assert entry["before"]["thresholds"]["require_mrz"] is True
    assert entry["after"]["thresholds"]["require_mrz"] is False
    thresholds = tenant_config.FirestoreConfigProvider(SETTINGS).get_thresholds(ACME)
    assert not thresholds["require_mrz"]


def test_a_new_onboarding_a_repeated_one_and_one_with_changes(db: ProvisioningFirestore) -> None:
    _onboard()
    assert len(db.commits) == 1  # todo en una sola transacción
    assert not _onboard().changes
    assert len(db.commits) == 1
    _onboard(config={"thresholds": {"liveness_min": 0.5}}, overwrite=True)
    record = db.docs["platform_provisioning_changes/0000000002"]
    (entry,) = [e for e in json.loads(record["changes"]) if e["type"] == "TenantConfigChange"]
    assert entry["before"]["thresholds"]["liveness_min"] == 0.90
    assert entry["after"]["thresholds"]["liveness_min"] == 0.5
    assert record["previous_hash"] == db.docs[_FIRST]["change_hash"]
    assert _repository().verify_history().problems == ()


def test_revoke_unlisted_denies_the_old_client(db: ProvisioningFirestore) -> None:
    _onboard()
    _bind_client(db, "acme-req2", "acme")
    _onboard(requester_client="acme-req2", revoke_unlisted=True)
    authorization = tenant_config.FirestoreAuthorizationProvider(SETTINGS)
    assert authorization.authorize("acme-req2", ACME, "session:create")
    assert not authorization.authorize("acme-req", ACME, "session:create")
    assert not _onboard(requester_client="acme-req2", revoke_unlisted=True).changes


def test_two_simultaneous_onboardings_the_second_must_simulate_again(
    db: ProvisioningFirestore,
) -> None:
    first, second = _plan("acme"), _plan("globex")
    _apply(first)
    before = copy.deepcopy(db.docs)
    with pytest.raises(ConcurrencyError):
        _apply(second)
    assert db.docs == before
    _onboard("globex")


def test_a_concurrent_commit_during_the_transaction_loses_without_partial_writes(
    db: ProvisioningFirestore,
) -> None:
    first, second = _plan("acme"), _plan("globex")
    db.before_commit = lambda: _apply(first)
    with pytest.raises(ConcurrencyError):
        _apply(second)
    assert "platform_tenants/globex" not in db.docs
    assert not [path for path in db.docs if path.startswith("tenants/globex/")]
    assert _repository().snapshot().revision == 1
    assert _repository().verify_history().problems == ()


def test_persistent_contention_is_a_concurrency_error(db: ProvisioningFirestore) -> None:
    plan = _plan()
    db.always_abort = True
    with pytest.raises(ConcurrencyError):
        _apply(plan)


def test_a_value_changed_outside_the_operation_is_not_overwritten(
    db: ProvisioningFirestore,
) -> None:
    _onboard()
    repository = _repository()
    config = repository.snapshot().tenants["acme"].config
    assert config is not None
    stale = TenantConfigChange("acme", {**config, "tier": "regulado"}, dict(config))
    before = copy.deepcopy(db.docs)
    with pytest.raises(ConcurrencyError):
        repository.apply(ProvisioningChangeSet("op", "h", (stale,)), expected_revision=1)
    assert db.docs == before


def test_a_change_that_does_not_fit_is_rejected_before_writing(
    db: ProvisioningFirestore,
) -> None:
    changes = tuple(GrantChange("acme", f"p{i}", None, ("session:read",)) for i in range(499))
    with pytest.raises(ValidationError):
        _repository().apply(ProvisioningChangeSet("op", "h", changes), expected_revision=0)
    assert not db.commits


def test_a_document_of_another_tenant_stops_the_snapshot(db: ProvisioningFirestore) -> None:
    _onboard()
    db.docs["tenants/acme/meta/config"]["tenant_id"] = "globex"
    with pytest.raises(TenantIsolationError):
        _repository().snapshot()


# -- Cortes ----------------------------------------------------------------------


def test_a_cut_before_the_commit_leaves_nothing_and_can_be_resumed(
    db: ProvisioningFirestore,
) -> None:
    plan = _plan()
    before = copy.deepcopy(db.docs)
    db.cut_before_commit = True
    with pytest.raises(CutError):
        _apply(plan)
    assert db.docs == before
    db.cut_before_commit = False
    assert _onboard().plan_hash == plan.plan_hash
    assert tenant_config.FirestoreConfigProvider(SETTINGS).is_tenant_active(ACME)


def test_a_lost_response_after_the_commit_shows_nothing_left(db: ProvisioningFirestore) -> None:
    plan = _plan()
    db.cut_after_commit = True
    with pytest.raises(CutError):
        _apply(plan)
    db.cut_after_commit = False
    assert not _onboard().changes
    assert _repository().verify_history().problems == ()


def test_no_accepted_plan_worsens_another_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    accepted = 0
    for seed in range(20):
        rng = random.Random(seed)  # noqa: S311 - semilla fija, no es criptografía
        _install(monkeypatch)
        for _ in range(8):
            tenant = rng.choice(TENANTS)
            countries = tuple(rng.sample(("BO", "MX", "PY", "*"), rng.choice((1, 2))))
            pool = {c: p for c, p in PROVIDERS.items() if rng.random() < 0.9}
            before = _repository().snapshot()
            plan = PlanTenantOnboarding(_repository()).execute(
                _command(tenant, providers=_providers(countries, providers=pool), overwrite=True)
            )
            if not plan.accepted:
                continue
            accepted += 1
            _apply(plan)
            after = _repository().snapshot()
            assert not [
                i for i in compare(before, after) if i.blocking and i.tenant_id != tenant
            ], seed
    assert accepted > 20


# -- Catálogo: mismas filas y mismas lecturas que en AWS -------------------------

_GRID_COUNTRIES = (None, "BO", "MX", "PY", "*")
_GRID_DOCUMENTS = (None, "PASSPORT", "NATIONAL_ID", "*")


def _resolutions(registry: Any) -> dict[tuple[Any, ...], Any]:
    return {
        (capability, country, document_type, only_active): registry.list_providers(
            capability, country=country, document_type=document_type, only_active=only_active
        )
        for capability in PROVIDERS
        for country in _GRID_COUNTRIES
        for document_type in _GRID_DOCUMENTS
        for only_active in (True, False)
    }


def _scattered_rows(run: Any, deactivate: Any) -> None:
    """Filas sueltas: un solo país, versiones mezcladas y reactivación parcial."""
    run("acme", providers=_providers(("BO",), ("PASSPORT",)))
    run("globex", providers=_providers(("MX",), ("NATIONAL_ID",)))
    run("initech", providers=_providers(("PY",), version="2.0.0"))
    run("acme", providers=_providers(("*",), ("NATIONAL_ID",), version="3.0.0"))
    deactivate()
    run("acme", providers=_providers(("BO",), ("PASSPORT",)), reactivate_provider=True)


def test_scattered_rows_apply_and_read_like_on_aws(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _install(monkeypatch)
    aws = install_aws(monkeypatch)
    for tenant in TENANTS:
        aws.bind_client(f"{tenant}-req", tenant)
        aws.bind_client(f"{tenant}-rev", tenant)
    aws_settings = Settings(specs_bucket="specs")
    results = []
    for repository, registry in (
        (_repository(), persistence.FirestoreCapabilityRegistry(SETTINGS)),
        (
            DynamoDbProvisioningRepository(aws_settings),
            DynamoDbCapabilityRegistry(aws_settings),
        ),
    ):

        def run(tenant: str, repository: Any = repository, **overrides: Any) -> None:
            command = _command(tenant, spec_document=None, **overrides)
            plan = PlanTenantOnboarding(repository).execute(command)
            assert plan.accepted, plan.blockers
            ApplyProvisioningPlan(repository).execute(
                plan, confirmed_hash=plan.plan_hash, actor="op"
            )

        def deactivate(repository: Any = repository) -> None:
            if isinstance(repository, DynamoDbProvisioningRepository):
                rows: Any = aws.tables["og-dev-capability-registry"].values()
            else:
                rows = [data for path, data in db.docs.items() if path.startswith("catalog/")]
            for row in rows:
                row["active"] = False

        _scattered_rows(run, deactivate)
        results.append((_resolutions(registry), set(repository.snapshot().coverage)))

    assert results[0] == results[1]
    reads, coverage = results[0]
    ocr = Capability.OCR_DOCUMENT
    assert [p.version for p in reads[ocr, "BO", "PASSPORT", True]] == ["1.0.0"]
    assert reads[ocr, "MX", "PASSPORT", False] == ()
    assert reads[ocr, "MX", "NATIONAL_ID", True] == ()
    assert [p.version for p in reads[ocr, "MX", "NATIONAL_ID", False]] == ["1.0.0"]
    assert {row.active for row in coverage} == {True, False}


def test_a_catalog_larger_than_a_transaction_is_batched_and_survives_a_cut(
    db: ProvisioningFirestore,
) -> None:
    countries = tuple(f"{a}{b}" for a in "BCD" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    plan = _plan(providers=_providers((*countries, "*"), ("PASSPORT", "NATIONAL_ID")))
    assert len(plan.changes) > 500
    db.cut_after_commit = True
    with pytest.raises(CutError):
        _apply(plan)
    db.cut_after_commit = False
    assert not tenant_config.FirestoreConfigProvider(SETTINGS).is_tenant_active(ACME)
    retry = _onboard(providers=_providers((*countries, "*"), ("PASSPORT", "NATIONAL_ID")))
    assert 0 < len(retry.changes) < len(plan.changes)
    assert len(db.commits) > 2
    assert _repository().verify_history().problems == ()


def test_a_stale_value_stops_a_batched_change_before_the_catalog(
    db: ProvisioningFirestore,
) -> None:
    countries = tuple(f"{a}{b}" for a in "BCD" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    plan = _plan(providers=_providers((*countries, "*"), ("PASSPORT", "NATIONAL_ID")))
    db.docs["platform_tenants/acme"] = {"tenant_id": "acme"}
    with pytest.raises(ConcurrencyError):
        _apply(plan)
    assert not db.commits


def test_the_metadata_of_a_catalog_row_is_kept(db: ProvisioningFirestore) -> None:
    _onboard(providers=_providers(("BO",)), spec_document=None)
    path = "catalog/ocr.document.v1/providers/BO#*#1.0.0#textract_ocr"
    db.docs[path].update(metadata={"note": "x"}, active=False)
    _onboard(providers=_providers(("BO",)), spec_document=None, reactivate_provider=True)
    assert db.docs[path]["metadata"] == {"note": "x"}
    assert db.docs[path]["active"] is True


# -- Cadena de cambios -----------------------------------------------------------

_FIRST = "platform_provisioning_changes/0000000001"
_HEAD = "platform_provisioning/revision"


def _tamper(db: ProvisioningFirestore, how: str) -> None:
    last = max(p for p in db.docs if p.startswith("platform_provisioning_changes/"))
    if how == "last":
        db.docs[last]["declared_actor"] = "otro"
    elif how == "deleted":
        del db.docs[last]
    elif how == "occupied":
        following = db.docs[_HEAD]["revision"] + 1
        db.docs[f"platform_provisioning_changes/{following:010d}"] = dict(db.docs[last])
    elif how == "appended":
        db.docs["platform_provisioning_changes/9999999999"] = dict(db.docs[last])
    elif how == "head":
        db.docs[_HEAD]["change_hash"] = "0" * 64
    else:
        db.docs[_FIRST]["declared_actor"] = "otro"


@pytest.mark.parametrize("how", ["last", "deleted", "occupied", "head"])
def test_a_broken_last_record_stops_the_next_change(db: ProvisioningFirestore, how: str) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(db, how)
    before = copy.deepcopy(db.docs)
    with pytest.raises(IntegrityError):
        _apply(_plan("initech"))
    assert db.docs == before
    assert _repository().verify_history().problems


@pytest.mark.parametrize("how", ["last", "deleted", "occupied", "head"])
def test_an_acknowledged_break_is_written_and_the_chain_goes_on(
    db: ProvisioningFirestore, how: str
) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(db, how)
    revision = _apply(_plan("initech"), "restauración desde copia")
    record = db.docs[f"platform_provisioning_changes/{revision:010d}"]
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
    _onboard("initech", config={"thresholds": {"liveness_min": 0.5}}, overwrite=True)


def test_an_old_tampered_record_or_a_foreign_one_is_found_by_the_full_verification(
    db: ProvisioningFirestore,
) -> None:
    _onboard("acme")
    _onboard("globex")
    _tamper(db, "first")
    _tamper(db, "appended")
    _apply(_plan("initech"))
    problems = _repository().verify_history().problems
    assert any(p.startswith("CHANGE#0000000001") for p in problems)
    assert any("no encadena" in p for p in problems)


def test_a_forged_chain_break_does_not_hide_a_deleted_record(db: ProvisioningFirestore) -> None:
    for tenant in TENANTS:
        _onboard(tenant)
    del db.docs["platform_provisioning_changes/0000000002"]
    third = db.docs["platform_provisioning_changes/0000000003"]
    third["chain_break"] = json.dumps({"reason": "falso"})
    third["change_hash"] = record_digest({k: v for k, v in third.items() if k != "change_hash"})
    db.docs[_HEAD]["change_hash"] = third["change_hash"]
    report = _repository().verify_history()
    assert report.problems == ("CHANGE#0000000003: salto de numeración, se esperaba 0000000002",)


@pytest.mark.parametrize("stored", ["no es JSON", "[1]"])
def test_an_unreadable_chain_break_is_reported_and_does_not_abort(
    db: ProvisioningFirestore, stored: str
) -> None:
    _onboard("acme")
    db.docs[_FIRST]["chain_break"] = stored
    problems = _repository().verify_history().problems
    assert any("no se puede leer" in problem for problem in problems)


def test_a_break_is_only_acknowledged_when_there_is_one(db: ProvisioningFirestore) -> None:
    _onboard()
    before = copy.deepcopy(db.docs)
    with pytest.raises(ValidationError):
        _apply(_plan("globex"), "motivo")
    assert db.docs == before


# -- Destino, nombres y Bolivia --------------------------------------------------


def test_the_destination_distinguishes_project_database_and_name(
    db: ProvisioningFirestore,
) -> None:
    def destination(settings: Settings) -> str:
        return provisioning.FirestoreProvisioningRepository(settings).snapshot().destination

    assert destination(SETTINGS) == "gcp:proj:plataforma"
    # La base de operación no forma parte del destino: el alta no la toca.
    assert destination(replace(SETTINGS, firestore_database="otra")) == "gcp:proj:plataforma"
    named = replace(SETTINGS, destination_name="cliente-a")
    assert destination(named) == "gcp:proj:plataforma:cliente-a"


@pytest.mark.parametrize("name", ["Foo/Bar", "salto\n", " Flujo", "", "x" * 129])
def test_an_invalid_spec_name_writes_nothing(db: ProvisioningFirestore, name: str) -> None:
    with pytest.raises(SpecValidationError):
        PlanTenantOnboarding(_repository()).execute(
            _command(spec_document=spec_document(name=name))
        )
    assert not db.commits


def test_a_global_publication_shows_the_change_for_another_tenant(
    db: ProvisioningFirestore,
) -> None:
    _publish(spec_document(countries=("*",)))
    _onboard("acme", spec_document=None)
    plan = PlanGlobalPublication(_repository()).execute(
        spec_document(countries=("*",), version="1.1.0")
    )
    assert plan.accepted, plan.blockers
    changed = [i for i in plan.impacts if i.tenant_id == "acme"]
    assert changed
    assert all((i.before.spec_version, i.after.spec_version) == ("1.0.0", "1.1.0") for i in changed)
    _apply(plan)
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    assert specs.list_versions("GLOBAL:Standard-eKYC-Latam") == ("1.0.0", "1.1.0")


def _delegating_acme() -> None:
    _publish(spec_document(countries=("*",)))
    _onboard(
        config={"decision_issuer": "MIDDLEWARE"},
        providers=_providers(("MX",)),
        spec_document=None,
    )


def _bolivia_command(**config: Any) -> OnboardingCommand:
    return _command(
        config=config, providers=_providers(("BO",)), spec_document=None, overwrite=True
    )


def test_a_delegating_tenant_is_rejected_in_bolivia(db: ProvisioningFirestore) -> None:
    _delegating_acme()
    plan = PlanTenantOnboarding(_repository()).execute(_bolivia_command())
    assert any(reason.startswith("Bolivia") for reason in plan.blockers)
    before = copy.deepcopy(db.docs)
    with pytest.raises(DomainError):
        _apply(plan)
    assert db.docs == before


def test_a_partial_state_is_not_consolidated_by_the_next_request(
    db: ProvisioningFirestore,
) -> None:
    """Una transacción no deja este estado; aquí se arma aplicando solo el catálogo."""
    _delegating_acme()
    repository = _repository()
    plan = PlanTenantOnboarding(repository).execute(
        _bolivia_command(decision_issuer="SIGNALS_ONLY")
    )
    assert any("se corta" in reason for reason in plan.blockers)
    coverage = tuple(c for c in plan.changes if isinstance(c, CoverageChange))
    repository.apply(
        ProvisioningChangeSet("op", plan.plan_hash, coverage), expected_revision=plan.revision
    )
    again = PlanTenantOnboarding(repository).execute(_bolivia_command())
    assert any(reason.startswith("Bolivia") for reason in again.blockers)


# -- Orden de carga: la ejecución resuelve lo que predijo la simulación -----------


def _runtime_registry() -> Any:
    """La carga del contenedor de Google (`build_gcp_container`)."""
    return load_published_specs(persistence.FirestoreFlowSpecRepository(SETTINGS).published())


def _assert_runtime_matches_simulation() -> set[OutcomeKind]:
    registry = _runtime_registry()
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
        assert outcome.kind in {OutcomeKind.EXECUTABLE, OutcomeKind.NOT_PROVISIONED}, (tenant, key)
        assert (outcome.spec_key, outcome.spec_version) == (spec.key, spec.version), (tenant, key)
    return seen


def test_ambiguous_global_specs_leave_bolivia_blocked_as_simulated(
    db: ProvisioningFirestore,
) -> None:
    _publish(spec_document(name="Flujo", countries=("BO", "MX")))
    _publish(spec_document(name="Flujo-b", countries=("MX", "PY")))
    _onboard("acme", config={"decision_issuer": "MIDDLEWARE"}, spec_document=None)
    with pytest.raises(AmbiguousFlowSpecError):
        _runtime_registry().resolve(tenant_id="acme", country="BO", document_type="PASSPORT")
    _assert_runtime_matches_simulation()


def test_the_runtime_resolves_what_the_simulation_predicted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = ("Flujo", "Flujo-b", "Flujo--1", "Flujo b", "Flujo.b", "Flujo_b", "Flujo:b", "Fluj")
    seen: set[OutcomeKind] = set()
    for seed in range(40):
        rng = random.Random(seed)  # noqa: S311 - semilla fija, no es criptografía
        _install(monkeypatch)
        _onboard("acme", spec_document=None)
        specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
        for name in rng.sample(names, 4):
            # Por fuera del alta: así quedan publicadas specs que empatan.
            specs.publish(
                spec_document(
                    name=name,
                    tenant=rng.choice(("GLOBAL", "GLOBAL", "acme")),
                    version=rng.choice(("1.0.0", "1.0.1", "10.0.0")),
                    countries=tuple(rng.sample(("BO", "MX", "PY"), 2)),
                    priority=rng.choice((10, 10, 100)),
                )
            )
        seen |= _assert_runtime_matches_simulation()
    assert {OutcomeKind.AMBIGUOUS, OutcomeKind.EXECUTABLE} <= seen


# -- La forma del contenido nunca hace fallar la aplicación ------------------------


def _awkward_spec() -> dict[str, Any]:
    """Formas que Firestore rechaza en un mapa nativo y que la spec admite."""
    document = spec_document(name="Flow-acme", tenant="acme")
    deep: Any = "fondo"
    for _ in range(25):
        deep = {"n": deep}
    document["steps"][0]["inputs"] = {
        "roi": [[0, 0], [1, 1]],
        "__name__": "x",
        "": 1,
        "deep": deep,
        "texto": "año ñandú",
    }
    return document


@pytest.mark.parametrize("countries", [1, 78])
def test_a_spec_with_shapes_firestore_rejects_is_applied_and_read_back(
    db: ProvisioningFirestore, countries: int
) -> None:
    codes = [f"{a}{b}" for a in "BCD" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
    requested = ("*", *codes[: countries - 1])
    document = _awkward_spec()
    _onboard(providers=_providers(requested, ("PASSPORT", "NATIONAL_ID")), spec_document=document)
    assert len(db.commits) == 1 if countries == 1 else len(db.commits) > 2
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    (entry,) = tuple(specs.published())
    assert entry.load() == document
    assert entry.resolution["countries"] == ["BO", "MX"]
    _assert_runtime_matches_simulation()


def test_a_spec_too_large_for_a_document_is_rejected_when_simulating(
    db: ProvisioningFirestore,
) -> None:
    document = spec_document(name="Flow-acme")
    document["steps"][0]["inputs"] = {"blob": "ñ" * (persistence.MAX_SPEC_BYTES // 2)}
    plan = PlanTenantOnboarding(_repository()).execute(_command(spec_document=document))
    assert any("supera los" in reason for reason in plan.blockers)
    with pytest.raises(DomainError):
        _apply(plan)
    assert not db.commits
    document["steps"][0]["inputs"] = {"blob": "x" * (persistence.MAX_SPEC_BYTES // 2)}
    _onboard(spec_document=document)


def test_a_damaged_document_only_affects_the_keys_its_resolution_declares(
    db: ProvisioningFirestore,
) -> None:
    _publish(spec_document(countries=("*",), priority=1))
    _publish(spec_document(name="Rota", countries=("PY",)))
    db.docs["flow_specs/GLOBAL:Rota--1.0.0"]["document"] = "{"
    registry = _runtime_registry()
    assert registry.resolve(tenant_id="acme", country="BO", document_type="PASSPORT")
    with pytest.raises(IntegrityError):
        registry.resolve(tenant_id="acme", country="PY", document_type="PASSPORT")
    _onboard(providers=_providers(("BO",)), spec_document=spec_document(countries=("BO",)))


@pytest.mark.parametrize("how", ["resolution", "hash", "missing", "other-spec"])
def test_an_altered_resolution_is_not_used(db: ProvisioningFirestore, how: str) -> None:
    """Sin criterios fiables, la spec dañada bloquea todo su ámbito y no solo lo que declaren."""
    _publish(spec_document(countries=("*",), priority=1))
    _publish(spec_document(name="Rota", countries=("PY",)))
    stored = db.docs["flow_specs/GLOBAL:Rota--1.0.0"]
    if how == "resolution":
        stored["resolution"] = stored["resolution"].replace("PY", "AR")
    elif how == "hash":
        stored["resolution_hash"] = "sha256:" + "0" * 64
    elif how == "missing":
        del stored["resolution_hash"]
    else:
        stored["content_hash"] = "sha256:" + "0" * 64
    stored["document"] = "{"
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    (broken,) = [e for e in specs.published() if e.key == "GLOBAL:Rota"]
    assert broken.resolution is None
    with pytest.raises(IntegrityError):
        _runtime_registry().resolve(tenant_id="acme", country="BO", document_type="PASSPORT")


# -- Paridad con las pruebas de AWS ------------------------------------------------


def test_the_evaluator_agrees_with_the_real_resolution(db: ProvisioningFirestore) -> None:
    _publish(spec_document(countries=("*",)))
    _onboard("acme")
    partial = {c: p for c, p in PROVIDERS.items() if c is not Capability.OCR_DOCUMENT}
    _onboard("globex", providers=_providers(("BO",), providers=partial), spec_document=None)
    # Dos specs globales empatadas y una dañada, publicadas por fuera de la operación.
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    specs.publish(spec_document(name="Tied", countries=("PY",)))
    specs.publish(spec_document(name="Zeta", countries=("PY",)))
    specs.publish(spec_document(name="Zzz", countries=("MX",), priority=500))
    db.docs["flow_specs/GLOBAL:Zzz--1.0.0"]["document"] = "{}"

    assert _assert_runtime_matches_simulation() == set(OutcomeKind)
    capabilities = persistence.FirestoreCapabilityRegistry(SETTINGS)
    registry = _runtime_registry()
    for (tenant, key), outcome in evaluate(_repository().snapshot()).items():
        if outcome.kind not in {OutcomeKind.EXECUTABLE, OutcomeKind.NOT_PROVISIONED}:
            continue
        spec = registry.resolve(
            tenant_id=tenant,
            country=key.country,
            document_type=key.document_type,
            tier=key.tier,
        ).spec
        chains = {
            str(step.capability.capability): capabilities.resolve_provider(
                TenantId(tenant),
                step.capability.capability,
                country=key.country,
                document_type=key.document_type,
            )
            for step in spec.steps
        }
        assert outcome.missing == tuple(sorted(n for n, chain in chains.items() if not chain))
        if outcome.kind is OutcomeKind.EXECUTABLE:
            assert dict(outcome.chains) == {
                name: tuple(f"{p.provider_id}@{p.version}" for p in chain)
                for name, chain in chains.items()
            }


@pytest.mark.parametrize(
    "name", ["ab", "A-1", "flujo_estandar", "Flujo estandar v2.1:MX", "__x__", "x" * 128]
)
def test_limit_names_are_published_and_resolved_by_the_runtime(
    db: ProvisioningFirestore, name: str
) -> None:
    document = spec_document(name=name)
    try:
        FlowSpec.parse(document)
    except SpecValidationError:
        pytest.skip("el núcleo no admite el nombre")
    _onboard(spec_document=document)
    resolved = _runtime_registry().resolve(tenant_id="acme", country="BO", document_type="PASSPORT")
    assert resolved.spec.name == name
    assert not _onboard(spec_document=document).changes


def test_a_previously_broken_global_spec_for_another_country_does_not_block(
    db: ProvisioningFirestore,
) -> None:
    _publish(spec_document(countries=("PY",)))
    persistence.FirestoreFlowSpecRepository(SETTINGS).publish(
        spec_document(name="Corrupta", countries=("PY",), priority=1)
    )
    db.docs["flow_specs/GLOBAL:Corrupta--1.0.0"]["document"] = "{}"
    _onboard(providers=_providers(("BO",)), spec_document=spec_document(countries=("BO",)))


def test_changing_the_issuer_first_allows_bolivia(db: ProvisioningFirestore) -> None:
    _delegating_acme()
    _onboard(
        config={"decision_issuer": "SIGNALS_ONLY"},
        providers=(),
        spec_document=None,
        overwrite=True,
    )
    plan = PlanTenantOnboarding(_repository()).execute(_bolivia_command())
    assert plan.accepted, plan.blockers
    _apply(plan)
    assert tenant_config.FirestoreConfigProvider(SETTINGS).get_decision_issuer(ACME) == (
        DecisionIssuer.SIGNALS_ONLY
    )


def _random_plan(rng: random.Random) -> ProvisioningPlan:
    repository = _repository()
    countries = tuple(rng.sample(("BO", "MX", "PY", "*"), rng.choice((1, 2))))
    document = spec_document(
        name=rng.choice(("Alfa", "Alfa-b", "Gama")),
        version=f"1.{rng.randrange(3)}.0",
        countries=countries,
        priority=rng.choice((10, 100)),
    )
    if rng.random() < 0.4:
        return PlanGlobalPublication(repository).execute(document)
    tenant = rng.choice(TENANTS)
    document["metadata"]["tenant"] = tenant
    pool = {c: p for c, p in PROVIDERS.items() if rng.random() < 0.9}
    return PlanTenantOnboarding(repository).execute(
        _command(
            tenant,
            providers=_providers(countries, ("PASSPORT", "NATIONAL_ID"), providers=pool),
            spec_document=document if rng.random() < 0.5 else None,
            overwrite=True,
        )
    )


def test_no_accepted_plan_worsens_another_tenant_even_after_a_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Un tope bajo obliga a escribir el catálogo en varios lotes.
    monkeypatch.setattr(provisioning, "TRANSACTION_LIMIT", 16)
    accepted = cuts = 0
    for seed in range(15):
        rng = random.Random(seed)  # noqa: S311 - semilla fija, no es criptografía
        db = _install(monkeypatch)
        for _ in range(8):
            plan = _random_plan(rng)
            if not plan.accepted:
                continue
            accepted += 1
            owners = {
                c.tenant_id for c in plan.changes if isinstance(c, TenantConfigChange | GrantChange)
            }
            owner = next(iter(owners), None)
            before = _repository().snapshot()
            saved = copy.deepcopy(db.docs)
            # Un corte en cada confirmación y, al final, la operación completa.
            offset = 0
            while True:
                db.docs = copy.deepcopy(saved)
                db.cut_at_commit = len(db.commits) + offset
                try:
                    _apply(plan)
                    finished = True
                except CutError:
                    finished = False
                    cuts += 1
                db.cut_at_commit = None
                current = _repository().snapshot()
                assert not [
                    i for i in compare(before, current) if i.blocking and i.tenant_id != owner
                ], seed
                if finished:
                    break
                offset += 1
            assert _repository().verify_history().problems == ()
    assert accepted > 20 and cuts > 40, (accepted, cuts)


# -- Garantías una por una ---------------------------------------------------------


def _apply_raw(*changes: Any, revision: int | None = None) -> int:
    repository = _repository()
    expected = repository.snapshot().revision if revision is None else revision
    return repository.apply(
        ProvisioningChangeSet("op", "h", tuple(changes)), expected_revision=expected
    )


def _rejects(db: ProvisioningFirestore, error: type[Exception], *changes: Any) -> None:
    before = copy.deepcopy(db.docs)
    with pytest.raises(error):
        _apply_raw(*changes)
    assert db.docs == before


@pytest.mark.parametrize("before", [None, ("session:read",)])
def test_a_grant_changed_since_the_simulation_is_not_overwritten(
    db: ProvisioningFirestore, before: tuple[str, ...] | None
) -> None:
    _onboard()
    stale = GrantChange("acme", "acme-req", before, ("session:create",))
    _rejects(db, ConcurrencyError, stale)


@pytest.mark.parametrize("before", [None, ProviderBinding("otro")])
def test_a_binding_changed_since_the_simulation_is_not_overwritten(
    db: ProvisioningFirestore, before: ProviderBinding | None
) -> None:
    _onboard()
    stale = BindingChange("acme", Capability.OCR_DOCUMENT, before, ProviderBinding("nuevo"))
    _rejects(db, ConcurrencyError, stale)


def test_fallbacks_are_read_back(db: ProvisioningFirestore) -> None:
    extra = ProviderRequest(Capability.OCR_DOCUMENT, "tesseract_ocr", "1.0.0", ("*",), ("*",))
    providers = (*_providers(), extra)
    _onboard(providers=providers)
    binding = _repository().snapshot().tenants["acme"].bindings[Capability.OCR_DOCUMENT]
    assert binding == ProviderBinding("textract_ocr", ("tesseract_ocr",))
    assert not _onboard(providers=providers).changes


def test_a_published_spec_stops_a_batched_change_before_the_catalog(
    db: ProvisioningFirestore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provisioning, "TRANSACTION_LIMIT", 16)
    plan = _plan(providers=_providers(("BO", "MX", "PY")))
    persistence.FirestoreFlowSpecRepository(SETTINGS).publish(
        spec_document(name="Flow-acme", tenant="acme")
    )
    before = copy.deepcopy(db.docs)
    with pytest.raises(ConcurrencyError):
        _apply(plan)
    assert db.docs == before


_CONCURRENT = {
    "revision": ("platform_provisioning/revision", "revision", 7),
    "catalog": ("catalog/ocr.document.v1/providers/BO#*#1.0.0#textract_ocr", "version", "9.9.9"),
    "config": ("tenants/acme/meta/config", "config", "{}"),
    "grant": ("tenants/acme/grants/acme-req", "actions", []),
    "binding": ("tenants/acme/capabilities/ocr.document.v1", "primary", "otro"),
}


@pytest.mark.parametrize("what", _CONCURRENT)
def test_a_write_between_the_reads_and_the_commit_is_detected(
    db: ProvisioningFirestore, what: str
) -> None:
    _onboard(providers=_providers(("BO",)), spec_document=None)
    path, name, value = _CONCURRENT[what]
    for data in (d for p, d in db.docs.items() if p.startswith("catalog/")):
        data["active"] = False
    plan = PlanTenantOnboarding(_repository()).execute(
        _command(
            providers=_providers(("BO",), providers={**PROVIDERS}),
            spec_document=None,
            config={"thresholds": {"liveness_min": 0.5}},
            requester_client="acme-req",
            reactivate_provider=True,
            overwrite=True,
        )
    )
    assert plan.accepted, plan.blockers
    repository = _repository()
    snapshot = repository.snapshot()
    record = snapshot.tenants["acme"]
    (row,) = [r for r in snapshot.coverage if r.provider_id == "textract_ocr"]
    changes = {
        "revision": plan.changes[:1],
        "catalog": (CoverageChange(row, replace(row, active=True)),),
        "config": (TenantConfigChange("acme", record.config, {"active": True}),),
        "grant": (GrantChange("acme", "acme-req", record.grants["acme-req"], ("session:read",)),),
        "binding": (
            BindingChange(
                "acme",
                Capability.OCR_DOCUMENT,
                record.bindings[Capability.OCR_DOCUMENT],
                ProviderBinding("nuevo"),
            ),
        ),
    }[what]
    db.before_commit = lambda: db.docs[path].update({name: value})
    with pytest.raises(ConcurrencyError):
        repository.apply(
            ProvisioningChangeSet("op", "h", tuple(changes)), expected_revision=snapshot.revision
        )
    assert db.docs[path][name] == value
    assert repository.snapshot().revision == (7 if what == "revision" else snapshot.revision)


def test_a_spec_published_between_the_reads_and_the_commit_is_detected(
    db: ProvisioningFirestore,
) -> None:
    plan = _plan()
    specs = persistence.FirestoreFlowSpecRepository(SETTINGS)
    db.before_commit = lambda: specs.publish(spec_document(name="Flow-acme", tenant="acme"))
    with pytest.raises(ConcurrencyError):
        _apply(plan)
    assert "platform_tenants/acme" not in db.docs


def test_an_occupied_document_at_commit_is_a_concurrency_error(
    db: ProvisioningFirestore,
) -> None:
    plan = _plan()

    def occupied() -> None:
        raise AlreadyExists("registro")

    db.before_commit = occupied
    with pytest.raises(ConcurrencyError):
        _apply(plan)


def test_a_snapshot_read_while_the_plane_changes_is_read_again(
    db: ProvisioningFirestore, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository()
    original = provisioning.FirestoreProvisioningRepository._read
    pending = [_plan()]

    def read(self: Any, database: Any, revision: int) -> Any:
        result = original(self, database, revision)
        if pending:
            plan = pending.pop()
            monkeypatch.setattr(provisioning.FirestoreProvisioningRepository, "_read", original)
            _apply(plan)
            monkeypatch.setattr(provisioning.FirestoreProvisioningRepository, "_read", read)
        return result

    monkeypatch.setattr(provisioning.FirestoreProvisioningRepository, "_read", read)
    snapshot = repository.snapshot()
    assert snapshot.revision == 1
    assert snapshot.tenants["acme"].config is not None


def test_a_break_is_acknowledged_once_when_the_change_takes_several_batches(
    db: ProvisioningFirestore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _onboard("acme")
    _tamper(db, "head")
    monkeypatch.setattr(provisioning, "TRANSACTION_LIMIT", 16)
    revision = _apply(_plan("globex", providers=_providers(("BO", "MX", "PY"))), "motivo")
    assert revision > 2
    marked = [p for p, d in db.docs.items() if "chain_break" in d]
    assert marked == ["platform_provisioning_changes/0000000002"]


@pytest.mark.parametrize(
    "stored",
    [
        {"actions": "session:create"},
        {"actions": ["session:create", 1]},
        {"principal": "otro"},
    ],
)
def test_a_malformed_grant_is_read_as_granting_nothing(
    db: ProvisioningFirestore, stored: dict[str, Any]
) -> None:
    _onboard()
    db.docs["tenants/acme/grants/acme-req"].update(stored)
    assert _repository().snapshot().tenants["acme"].grants["acme-req"] == ()


@pytest.mark.parametrize("principal", ["a/b", "..", "__x__", ""])
def test_an_invalid_principal_is_rejected_before_writing(
    db: ProvisioningFirestore, principal: str
) -> None:
    _rejects(db, ValidationError, GrantChange("acme", principal, None, ("session:read",)))


def test_catalog_row_identifiers_never_collide_and_never_have_slashes(
    db: ProvisioningFirestore,
) -> None:
    row_id = persistence.FirestoreCapabilityRegistry.row_id
    assert row_id("BO", "*", "a#b", "c") != row_id("BO", "*", "a", "b#c")
    assert "/" not in row_id("BO", "*", "1/0", "a/b")
    registry = persistence.FirestoreCapabilityRegistry(SETTINGS)
    registry.register_provider(
        Capability.OCR_DOCUMENT,
        ProviderRef("a/b", "1.0.0"),
        countries=["BO"],
        document_types=["*"],
    )
    assert registry.is_active(Capability.OCR_DOCUMENT, "a/b")
    assert all(p.count("/") == 3 for p in db.docs if p.startswith("catalog/"))


# -- El script, sin cambios de interfaz ------------------------------------------


def _script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "provision.py"
    spec = importlib.util.spec_from_file_location("provision_script_gcp", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_script_works_on_google(
    db: ProvisioningFirestore,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OG_CLOUD_PROVIDER", "gcp")
    monkeypatch.setenv("OG_GCP_PROJECT", "proj")
    monkeypatch.setenv("OG_FIRESTORE_PLATFORM_DATABASE", "plataforma")
    request = tmp_path / "alta.json"
    request.write_text(
        json.dumps(
            {
                "tenant_id": "acme",
                "providers": [
                    {"capability": str(c), "provider_id": p, "countries": ["*"]}
                    for c, p in PROVIDERS.items()
                ],
            }
        ),
        "utf-8",
    )
    spec = tmp_path / "flujo.json"
    spec.write_text(json.dumps(spec_document(countries=("*",))), "utf-8")
    script = _script()
    clients = ["--requester-client", "acme-req", "--reviewer-client", "acme-rev"]
    onboard = ["onboard", "--request", str(request), *clients]
    publish = ["publish-global", "--spec", str(spec)]

    for command in (publish, onboard):
        assert script.main(command) == 0
        output = capsys.readouterr().out
        assert "Destino: gcp:proj:plataforma" in output
        found = re.search(r"Huella del plan: ([0-9a-f]{64})", output)
        assert found
        assert script.main([*command, "--apply", "--actor", "op", "--plan", found[1]]) == 0
        capsys.readouterr()

    assert script.main(["verify-chain"]) == 0
    assert "Revisión: 2. Registros: 2." in capsys.readouterr().out


def test_the_script_does_not_blame_aws_for_a_google_error(
    db: ProvisioningFirestore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class PermissionDenied(Exception):  # noqa: N818 - imita el nombre de google.api_core
        pass

    def fail(*args: Any) -> None:
        raise PermissionDenied("projects/proj/databases/(default)")

    monkeypatch.setenv("OG_CLOUD_PROVIDER", "gcp")
    monkeypatch.setenv("OG_GCP_PROJECT", "proj")
    monkeypatch.setenv("OG_FIRESTORE_PLATFORM_DATABASE", "plataforma")
    monkeypatch.setattr(provisioning, "firestore_client", fail)
    assert _script().main(["verify-chain"]) == 3
    error = capsys.readouterr().err
    assert error.strip() == "Error del proveedor de nube: PermissionDenied"
