"""Catálogo de capacidades y specs en AWS, con dobles hechos a mano (sin `boto3`)."""

from __future__ import annotations

import json
from io import BytesIO
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import (
    DynamoDbCapabilityRegistry,
    DynamoDbFlowSpecRepository,
)
from onboarding_generico.adapters.inmemory import InMemoryCapabilityRegistry
from onboarding_generico.config import Settings
from onboarding_generico.domain.enums import Capability
from onboarding_generico.domain.value_objects import ProviderRef, TenantId
from onboarding_generico.ports.repository import CapabilityRegistryRepository

TENANT = TenantId("acme")
OCR = Capability.OCR_DOCUMENT


class _Table:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def put_item(self, **kw: Any) -> None:
        self.items[(kw["Item"]["PK"], kw["Item"]["SK"])] = dict(kw["Item"])

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, **kw: Any) -> None:
        self.items.pop((kw["Key"]["PK"], kw["Key"]["SK"]), None)

    def query(self, **kw: Any) -> dict[str, Any]:
        assert kw["KeyConditionExpression"] == "PK = :pk"
        pk = kw["ExpressionAttributeValues"][":pk"]
        rows = [dict(i) for key, i in sorted(self.items.items()) if key[0] == pk]
        # Páginas de una fila, para ejercitar la paginación.
        start = kw.get("ExclusiveStartKey", {}).get("n", 0)
        out: dict[str, Any] = {"Items": rows[start : start + 1]}
        if start + 1 < len(rows):
            out["LastEvaluatedKey"] = {"n": start + 1}
        return out


class _Resource:
    def __init__(self) -> None:
        self.tables: dict[str, _Table] = {}

    def Table(self, name: str) -> _Table:  # noqa: N802 - nombre de la API de boto3
        return self.tables.setdefault(name, _Table())


@pytest.fixture()
def dynamo(monkeypatch: pytest.MonkeyPatch) -> _Resource:
    fake = _Resource()
    monkeypatch.setattr(persistence, "resource", lambda service, region: fake)
    return fake


@pytest.fixture(params=["memoria", "dynamodb"])
def registry(request: pytest.FixtureRequest, dynamo: _Resource) -> CapabilityRegistryRepository:
    if request.param == "memoria":
        return InMemoryCapabilityRegistry()
    return DynamoDbCapabilityRegistry(Settings())


def _register(
    registry: CapabilityRegistryRepository,
    provider_id: str,
    countries: tuple[str, ...],
    active: bool = True,
    version: str = "1.0.0",
) -> None:
    registry.register_provider(
        OCR,
        ProviderRef(provider_id, version),
        countries=countries,
        document_types=["*"],
        active=active,
    )


def _resolve(registry: CapabilityRegistryRepository, country: str) -> list[str]:
    chain = registry.resolve_provider(TENANT, OCR, country=country, document_type="NATIONAL_ID")
    return [p.provider_id for p in chain]


def test_resolution_filters_by_coverage(registry: CapabilityRegistryRepository) -> None:
    _register(registry, "a", ("MX",))
    _register(registry, "b", ("*",))
    _register(registry, "c", ("BO",), active=False)
    assert _resolve(registry, "BO") == []  # sin vínculo
    registry.bind_tenant(TENANT, OCR, primary="a", fallbacks=["c", "b", "ausente"])
    assert _resolve(registry, "MX") == ["a", "b"]
    assert _resolve(registry, "BO") == ["b"]


def test_same_version_providers_do_not_overwrite_each_other(
    registry: CapabilityRegistryRepository,
) -> None:
    _register(registry, "a", ("MX",))
    _register(registry, "b", ("MX",))
    assert {p.provider_id for p in registry.list_providers(OCR, country="MX")} == {"a", "b"}
    assert all(p.version == "1.0.0" for p in registry.list_providers(OCR))


def test_registering_again_replaces_the_previous_registration(
    registry: CapabilityRegistryRepository,
) -> None:
    _register(registry, "a", ("MX", "BO"))
    _register(registry, "a", ("BO",), version="2.0.0")
    assert registry.list_providers(OCR, country="MX") == ()
    assert [p.version for p in registry.list_providers(OCR)] == ["2.0.0"]


class _S3:
    """Dos páginas de claves."""

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        if "ContinuationToken" not in kw:
            return {
                "Contents": [{"Key": "k/1.json"}],
                "IsTruncated": True,
                "NextContinuationToken": "t",
            }
        return {"Contents": [{"Key": "k/2.json"}, {"Key": "k/notas.txt"}]}

    def get_object(self, **kw: Any) -> dict[str, Any]:
        return {"Body": BytesIO(json.dumps({"clave": kw["Key"]}).encode())}


def test_list_all_reads_every_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(persistence, "client", lambda service, region: _S3())
    repo = DynamoDbFlowSpecRepository(Settings(specs_bucket="specs"))
    assert repo.list_all() == ({"clave": "k/1.json"}, {"clave": "k/2.json"})
