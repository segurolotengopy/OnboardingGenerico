"""Plano de control en memoria y su fábrica, fuera del contenedor de ejecución."""

from __future__ import annotations

from dataclasses import fields

import pytest
from provisioning_support import PROVIDERS, spec_document

from onboarding_generico.adapters.gcp.provisioning import FirestoreProvisioningRepository
from onboarding_generico.adapters.inmemory.provisioning import InMemoryProvisioningRepository
from onboarding_generico.application.provision_tenant import (
    ApplyProvisioningPlan,
    OnboardingCommand,
    PlanTenantOnboarding,
    ProviderRequest,
)
from onboarding_generico.config import Settings
from onboarding_generico.container import Container, build_provisioning
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import ConcurrencyError
from onboarding_generico.ports.provisioning import ProvisioningChangeSet, TenantRegistration

COMMAND = OnboardingCommand(
    tenant_id="acme",
    requester_client="req",
    reviewer_client="rev",
    providers=tuple(ProviderRequest(c, p, "1.0.0", ("*",), ("*",)) for c, p in PROVIDERS.items()),
    spec_document=spec_document(),
)


def test_onboarding_round_trip_and_second_run_without_changes() -> None:
    repository = InMemoryProvisioningRepository()
    for client in ("req", "rev"):
        repository.bind_client(client, TenantId("acme"))
    plan = PlanTenantOnboarding(repository).execute(COMMAND)
    assert plan.accepted, plan.blockers
    apply = ApplyProvisioningPlan(repository)
    assert apply.execute(plan, confirmed_hash=plan.plan_hash, actor="op") == 1
    again = PlanTenantOnboarding(repository).execute(COMMAND)
    assert again.accepted and not again.changes
    assert apply.execute(again, confirmed_hash=again.plan_hash, actor="op") == 1
    assert len(repository.log) == 1


def test_stale_revision_and_stale_value_write_nothing() -> None:
    repository = InMemoryProvisioningRepository()
    change = ProvisioningChangeSet("op", "h", (TenantRegistration("acme"),))
    with pytest.raises(ConcurrencyError):
        repository.apply(change, expected_revision=3)
    repository.apply(change, expected_revision=0)
    with pytest.raises(ConcurrencyError):
        repository.apply(change, expected_revision=1)
    assert repository.snapshot().revision == 1


def test_only_build_provisioning_chooses_the_adapter() -> None:
    built = build_provisioning(Settings())
    assert isinstance(built, InMemoryProvisioningRepository)
    on_gcp = build_provisioning(
        Settings(cloud_provider="gcp", gcp_project="p", firestore_platform_database="plataforma")
    )
    assert isinstance(on_gcp, FirestoreProvisioningRepository)


def test_the_runtime_container_does_not_get_the_provisioning_port() -> None:
    assert not [f.name for f in fields(Container) if "provision" in f"{f.name} {f.type}".lower()]
