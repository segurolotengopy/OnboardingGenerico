"""Reglas de tenencia compartidas por los adaptadores y el alta."""

from __future__ import annotations

from onboarding_generico.adapters.aws import tenant_config
from onboarding_generico.adapters.inmemory import security
from onboarding_generico.domain import tenancy


def test_the_old_locations_reexport_the_same_definitions() -> None:
    assert security.DEFAULT_TENANT_CONFIG is tenancy.DEFAULT_TENANT_CONFIG
    assert security.InMemoryAuthorizationProvider.ACTIONS == tenancy.TENANT_ACTIONS
    assert tenant_config.KNOWN_TIERS is tenancy.KNOWN_TIERS
    assert tenant_config.DEDICATED_TIERS is tenancy.DEDICATED_TIERS


def test_partial_thresholds_are_combined_with_the_defaults() -> None:
    merged = tenancy.merge_tenant_config({"thresholds": {"liveness_min": 0.95}})
    defaults = tenancy.DEFAULT_TENANT_CONFIG["thresholds"]
    assert merged["thresholds"] == {**defaults, "liveness_min": 0.95}
    assert defaults["liveness_min"] == 0.90


def test_roles_do_not_overlap() -> None:
    assert not tenancy.REQUESTER_ACTIONS & tenancy.REVIEWER_ACTIONS
    assert tenancy.REQUESTER_ACTIONS <= tenancy.TENANT_ACTIONS
    assert tenancy.REVIEWER_ACTIONS <= tenancy.TENANT_ACTIONS
    assert tenancy.PURGE_ACTIONS <= tenancy.TENANT_ACTIONS
