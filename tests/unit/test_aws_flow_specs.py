"""Specs publicadas en AWS: inmutabilidad, verificación del hash y aislamiento al cargar."""

from __future__ import annotations

import copy
import json
from io import BytesIO
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence
from onboarding_generico.adapters.aws.persistence import DynamoDbFlowSpecRepository
from onboarding_generico.adapters.aws.spec_registry import load_flow_spec_registry
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.config import Settings
from onboarding_generico.errors import AmbiguousFlowSpecError, IntegrityError


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Aws:
    """S3 (páginas de una clave) y tabla del núcleo."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def Table(self, name: str) -> _Aws:  # noqa: N802 - hace también de recurso
        return self

    def put_object(self, **kw: Any) -> None:
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, **kw: Any) -> dict[str, Any]:
        if kw["Key"] not in self.objects:
            raise _ClientError("NoSuchKey")
        return {"Body": BytesIO(self.objects[kw["Key"]])}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        keys = sorted(self.objects)
        start = int(kw.get("ContinuationToken", "0"))
        page: dict[str, Any] = {"Contents": [{"Key": k} for k in keys[start : start + 1]]}
        if start + 1 < len(keys):
            page |= {"IsTruncated": True, "NextContinuationToken": str(start + 1)}
        return page

    def put_item(self, **kw: Any) -> None:
        key = (kw["Item"]["PK"], kw["Item"]["SK"])
        if key in self.items:
            raise _ClientError("ConditionalCheckFailedException")
        self.items[key] = kw["Item"]

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": item} if item else {}


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    monkeypatch.setattr(persistence, "resource", lambda service, region: fake)
    return fake


@pytest.fixture()
def repo(aws: _Aws) -> DynamoDbFlowSpecRepository:
    return DynamoDbFlowSpecRepository(Settings(specs_bucket="specs"))


@pytest.fixture()
def spec(flow_spec_document: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(flow_spec_document)


def _variant(spec: dict[str, Any], **metadata: str) -> dict[str, Any]:
    out = copy.deepcopy(spec)
    out["metadata"].update(metadata)
    return out


def _key_of(document: dict[str, Any]) -> tuple[str, str, str]:
    parsed = FlowSpec.parse(document)
    return parsed.tenant, parsed.key, parsed.version


def _resolve(registry: Any, document: dict[str, Any], tenant: str) -> Any:
    resolution = FlowSpec.parse(document).resolution
    country, kind, tier = (
        values[0] if values[0] != "*" else fallback
        for values, fallback in (
            (resolution.countries, "BO"),
            (resolution.document_types, "NATIONAL_ID"),
            (resolution.tiers, "IAL2"),
        )
    )
    return registry.resolve(tenant_id=tenant, country=country, document_type=kind, tier=tier)


def test_a_rejected_republication_does_not_change_what_is_served(
    repo: DynamoDbFlowSpecRepository, spec: dict[str, Any]
) -> None:
    repo.publish(spec)
    altered = copy.deepcopy(spec)
    altered["metadata"]["description"] = "alterada"
    altered["resolution"]["priority"] = 99
    with pytest.raises(_ClientError):
        repo.publish(altered)
    _, key, version = _key_of(spec)
    assert repo.get_version(key, version) == spec
    assert repo.list_all() == (spec,)


def test_tampered_content_is_not_served(
    repo: DynamoDbFlowSpecRepository, aws: _Aws, spec: dict[str, Any]
) -> None:
    repo.publish(spec)
    (name,) = aws.objects
    altered = copy.deepcopy(spec)
    altered["resolution"]["priority"] = 99
    aws.objects[name] = json.dumps(altered).encode()
    _, key, version = _key_of(spec)
    with pytest.raises(IntegrityError):
        repo.get_version(key, version)
    with pytest.raises(IntegrityError):
        repo.list_all()
    del aws.objects[name]
    with pytest.raises(IntegrityError):
        repo.get_version(key, version)
    assert repo.get_version(key, "9.9.9") is None


def test_a_corrupt_spec_only_fails_its_own_tenant(
    repo: DynamoDbFlowSpecRepository, aws: _Aws, spec: dict[str, Any]
) -> None:
    good = _variant(spec, tenant="sano")
    bad = _variant(spec, tenant="roto")
    repo.publish(good)
    repo.publish(bad)
    name = next(k for k in aws.objects if k.startswith("roto:"))
    aws.objects[name] = b"no es json"
    registry = load_flow_spec_registry(repo)
    assert _resolve(registry, good, "sano").spec.tenant == "sano"
    with pytest.raises(ValueError):
        _resolve(registry, bad, "roto")


def test_ambiguous_specs_fail_at_resolution_and_not_at_start(
    repo: DynamoDbFlowSpecRepository, spec: dict[str, Any]
) -> None:
    good = _variant(spec, tenant="sano")
    for document in (good, _variant(spec, tenant="x"), _variant(spec, tenant="x", name="otra")):
        repo.publish(document)
    registry = load_flow_spec_registry(repo)
    assert _resolve(registry, good, "sano").spec.tenant == "sano"
    with pytest.raises(AmbiguousFlowSpecError):
        _resolve(registry, spec, "x")
