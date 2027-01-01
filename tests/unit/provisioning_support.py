"""Constructores de fotos y specs para las pruebas del aprovisionamiento."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.domain.enums import Capability
from onboarding_generico.domain.tenancy import DEFAULT_TENANT_CONFIG
from onboarding_generico.ports.provisioning import (
    CoverageRow,
    ProviderBinding,
    ProvisioningSnapshot,
    PublishedSpec,
    TenantRecord,
)

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "flow_standard_ekyc_latam.json"

#: Proveedores que cubren todos los pasos de la spec de ejemplo.
PROVIDERS: dict[Capability, str] = {
    Capability.DOCUMENT_ALIGNMENT: "opencv_alignment",
    Capability.OCR_DOCUMENT: "textract_ocr",
    Capability.MRZ_PARSE: "local_mrz",
    Capability.EXTRACTION_SEMANTIC: "claude_primary",
    Capability.VALIDATION_CROSSFIELD: "internal_crossfield",
    Capability.BIOMETRICS_LIVENESS: "saas_liveness",
    Capability.BIOMETRICS_FACEMATCH: "insightface_match",
}


def spec_document(
    *,
    name: str = "Standard-eKYC-Latam",
    tenant: str = "GLOBAL",
    version: str = "1.0.0",
    countries: Sequence[str] = ("BO", "MX"),
    document_types: Sequence[str] = ("PASSPORT",),
    priority: int = 100,
) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    document["metadata"].update(name=name, tenant=tenant, version=version)
    document["resolution"] = {
        "countries": list(countries),
        "document_types": list(document_types),
        "tiers": ["IAL2"],
        "priority": priority,
    }
    return document


def without_mrz(document: dict[str, Any]) -> dict[str, Any]:
    """La misma spec sin el paso de MRZ: exige una capacidad menos."""
    document["steps"] = [step for step in document["steps"] if step["id"] != "mrz_parse"]
    for step in document["steps"]:
        if step["id"] == "cross_field_validation":
            step["depends_on"] = ["semantic_extraction"]
            del step["inputs"]["mrz_claims"]
    return document


def published(document: Mapping[str, Any]) -> PublishedSpec:
    spec = FlowSpec.parse(document)
    frozen = copy.deepcopy(dict(document))
    return PublishedSpec(
        key=spec.key,
        version=spec.version,
        resolution={
            "countries": list(spec.resolution.countries),
            "document_types": list(spec.resolution.document_types),
            "tiers": list(spec.resolution.tiers),
        },
        load=lambda: frozen,
    )


def rows(
    *,
    countries: Sequence[str] = ("*",),
    providers: Mapping[Capability, str] = PROVIDERS,
    active: bool = True,
    version: str = "1.0.0",
) -> tuple[CoverageRow, ...]:
    return tuple(
        CoverageRow(capability, provider, version, country, "*", active)
        for capability, provider in providers.items()
        for country in countries
    )


def tenant_record(
    tenant_id: str,
    *,
    providers: Mapping[Capability, str] = PROVIDERS,
    active: bool = True,
    registered: bool = True,
) -> TenantRecord:
    return TenantRecord(
        tenant_id=tenant_id,
        registered=registered,
        config={**DEFAULT_TENANT_CONFIG, "active": active},
        bindings={c: ProviderBinding(p) for c, p in providers.items()},
    )


def snapshot(
    *tenants: TenantRecord,
    specs: Sequence[Mapping[str, Any]] = (),
    coverage: Sequence[CoverageRow] | None = None,
) -> ProvisioningSnapshot:
    return ProvisioningSnapshot(
        revision=0,
        tenants={record.tenant_id: record for record in tenants},
        coverage=rows() if coverage is None else tuple(coverage),
        specs=tuple(published(document) for document in specs),
    )
