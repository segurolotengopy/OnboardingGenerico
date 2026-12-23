"""Tabla de la comprobación previa (plan, D3): caso por caso."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from provisioning_support import PROVIDERS, rows, snapshot, spec_document, tenant_record

from onboarding_generico.application.provisioning_impact import (
    UNNAMED_COUNTRY,
    Impact,
    OutcomeKind,
    ResolutionKey,
    compare,
    evaluate,
)
from onboarding_generico.domain.enums import Capability
from onboarding_generico.ports.provisioning import ProvisioningSnapshot, PublishedSpec

BO = ResolutionKey("BO", "PASSPORT", "IAL2")
MX = ResolutionKey("MX", "PASSPORT", "IAL2")
BASE = spec_document()
NO_OCR = {c: p for c, p in PROVIDERS.items() if c is not Capability.OCR_DOCUMENT}
NO_OCR_NO_MRZ = {c: p for c, p in NO_OCR.items() if c is not Capability.MRZ_PARSE}


def _at(
    before: ProvisioningSnapshot, after: ProvisioningSnapshot, key: ResolutionKey = BO
) -> Impact:
    (impact,) = [i for i in compare(before, after) if i.key == key and i.tenant_id == "acme"]
    return impact


def _acme(
    providers: Mapping[Capability, str] = PROVIDERS,
    specs: tuple[dict[str, Any], ...] = (BASE,),
    active: bool = True,
) -> ProvisioningSnapshot:
    return snapshot(tenant_record("acme", providers=providers, active=active), specs=specs)


def test_the_keys_include_unnamed_country_and_every_document_type() -> None:
    keys = {key for _, key in evaluate(_acme())}
    assert {k.country for k in keys} == {"BO", "MX", UNNAMED_COUNTRY}
    assert len({k.document_type for k in keys}) == 9
    assert len({k.tier for k in keys}) == 2


def test_each_outcome_kind() -> None:
    assert evaluate(_acme())["acme", BO].kind is OutcomeKind.EXECUTABLE
    assert evaluate(_acme(specs=()), keys=[BO])["acme", BO].kind is OutcomeKind.NO_FLOW
    missing = evaluate(_acme(NO_OCR))["acme", BO]
    assert missing.kind is OutcomeKind.NOT_PROVISIONED
    assert missing.missing == ("ocr.document.v1",)
    tied = _acme(specs=(BASE, spec_document(name="Other")))
    assert evaluate(tied)["acme", BO].kind is OutcomeKind.AMBIGUOUS
    broken = PublishedSpec("GLOBAL:Zeta", "1.0.0", None, lambda: {})
    state = replace(_acme(), specs=(broken,))
    assert evaluate(state, keys=[BO])["acme", BO].kind is OutcomeKind.BROKEN


def test_executable_to_any_failure_blocks() -> None:
    impact = _at(_acme(), _acme(NO_OCR))
    assert impact.blocking
    assert impact.before.kind is OutcomeKind.EXECUTABLE
    assert _at(_acme(), _acme(specs=())).blocking


def test_a_new_ambiguity_blocks() -> None:
    tied = (BASE, spec_document(name="Other"))
    for providers in (PROVIDERS, NO_OCR):
        impact = _at(_acme(providers), _acme(providers, tied))
        assert impact.blocking
        assert impact.after.kind is OutcomeKind.AMBIGUOUS


def test_more_missing_capabilities_block() -> None:
    assert _at(_acme(NO_OCR), _acme(NO_OCR_NO_MRZ)).blocking


def test_the_same_failure_or_an_improvement_only_informs() -> None:
    assert not _at(_acme(NO_OCR_NO_MRZ), _acme(NO_OCR)).blocking
    assert not _at(_acme(NO_OCR), _acme()).blocking
    tied = (BASE, spec_document(name="Other"))
    unchanged = _at(_acme(specs=tied), _acme(specs=tied))
    assert not unchanged.blocking


def test_another_spec_or_chain_informs_before_and_after() -> None:
    newer = spec_document(version="1.1.0")
    impact = _at(_acme(), _acme(specs=(BASE, newer)))
    assert not impact.blocking
    assert (impact.before.spec_version, impact.after.spec_version) == ("1.0.0", "1.1.0")
    other = {**PROVIDERS, Capability.OCR_DOCUMENT: "tesseract_ocr"}
    coverage = rows() + rows(providers={Capability.OCR_DOCUMENT: "tesseract_ocr"})
    before = replace(_acme(), coverage=coverage)
    after = replace(_acme(other), coverage=coverage)
    chained = _at(before, after)
    assert not chained.blocking
    assert chained.before.chains != chained.after.chains


def test_no_flow_to_no_provider_informs() -> None:
    impact = _at(_acme(NO_OCR, specs=()), _acme(NO_OCR))
    assert not impact.blocking
    assert impact.after.kind is OutcomeKind.NOT_PROVISIONED


def test_a_suspended_tenant_that_worsens_only_informs() -> None:
    impact = _at(_acme(active=False), _acme(NO_OCR, active=False))
    assert not impact.blocking
    assert "suspendido" in impact.reason


def test_a_provider_that_stops_covering_one_country_is_named() -> None:
    before = replace(_acme(), coverage=rows(countries=("BO", "MX")))
    after = replace(_acme(), coverage=rows(countries=("MX",)))
    assert _at(before, after, BO).blocking
    assert not [i for i in compare(before, after) if i.key == MX]
