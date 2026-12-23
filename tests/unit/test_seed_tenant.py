"""Alta de inquilinos en AWS: los adaptadores reales sobre dobles de DynamoDB y S3."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import types
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence, tenant_config
from onboarding_generico.adapters.aws.persistence import (
    DynamoDbCapabilityRegistry,
    DynamoDbFlowSpecRepository,
)
from onboarding_generico.adapters.aws.spec_registry import load_flow_spec_registry
from onboarding_generico.adapters.aws.tenant_config import (
    DynamoDbAuthorizationProvider,
    DynamoDbConfigProvider,
)
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import OnboardingError

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "seed_tenant.py"
_spec = importlib.util.spec_from_file_location("seed_tenant", _SCRIPT)
assert _spec is not None and _spec.loader is not None
seed = importlib.util.module_from_spec(_spec)
sys.modules["seed_tenant"] = seed  # `dataclass` busca el módulo por su nombre
_spec.loader.exec_module(seed)

TENANT = TenantId("acme")
SETTINGS = Settings(specs_bucket="specs")


class _Key:
    """Doble de `boto3.dynamodb.conditions.Key`: solo `eq` y `begins_with`."""

    def __init__(self, name: str) -> None:
        self.parts: dict[str, str] = {}
        self.name = name

    def eq(self, value: str) -> _Key:
        self.parts[self.name] = value
        return self

    begins_with = eq

    def __and__(self, other: _Key) -> _Key:
        self.parts |= other.parts
        return self


class _Aws:
    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        self.objects: dict[str, bytes] = {}
        self.writes = 0

    def Table(self, name: str) -> _Table:  # noqa: N802 - nombre de la API de boto3
        return _Table(self, self.tables.setdefault(name, {}))

    def put_object(self, **kw: Any) -> None:
        self.writes += 1
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, **kw: Any) -> dict[str, Any]:
        return {"Body": BytesIO(self.objects[kw["Key"]])}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        return {"Contents": [{"Key": key} for key in self.objects]}


class _Table:
    def __init__(self, aws: _Aws, items: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.aws, self.items = aws, items

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, **kw: Any) -> None:
        item = kw["Item"]
        key = (item["PK"], item["SK"])
        assert not ("ConditionExpression" in kw and key in self.items)
        self.aws.writes += 1
        self.items[key] = copy.deepcopy(item)

    def delete_item(self, **kw: Any) -> None:
        self.aws.writes += 1
        self.items.pop((kw["Key"]["PK"], kw["Key"]["SK"]), None)

    def query(self, **kw: Any) -> dict[str, Any]:
        condition = kw["KeyConditionExpression"]
        if isinstance(condition, _Key):
            pk, prefix = condition.parts["PK"], condition.parts["SK"]
        else:
            pk, prefix = kw["ExpressionAttributeValues"][":pk"], ""
        return {
            "Items": [
                copy.deepcopy(item)
                for (item_pk, sk), item in sorted(self.items.items())
                if item_pk == pk and sk.startswith(prefix)
            ]
        }


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws()
    monkeypatch.setattr(persistence, "client", lambda service, region: fake)
    for module in (persistence, tenant_config):
        monkeypatch.setattr(module, "resource", lambda service, region: fake)
    conditions = types.ModuleType("boto3.dynamodb.conditions")
    conditions.Key = _Key  # type: ignore[attr-defined]
    for name in ("boto3", "boto3.dynamodb"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "boto3.dynamodb.conditions", conditions)
    return fake


@pytest.fixture()
def request_(flow_spec_document: dict[str, Any]) -> Any:
    return seed.Request(
        tenant_id=TENANT,
        jurisdiction="MX",
        tier="standard",
        decision_issuer="SIGNALS_ONLY",
        clients=("client-a",),
        reviewers=("client-r",),
        spec_document=flow_spec_document,
    )


def _apply(request: Any, *, overwrite: bool = False) -> int:
    return int(seed.apply_plan(seed.build_plan(SETTINGS, request), overwrite=overwrite))


def _snapshot(aws: _Aws) -> str:
    return repr((sorted(aws.tables.items()), sorted(aws.objects.items())))


def test_planning_does_not_write(aws: _Aws, request_: Any) -> None:
    plan = seed.build_plan(SETTINGS, request_)
    assert {change.status for change in plan} == {seed.CREATE}
    assert aws.writes == 0


def test_the_items_are_the_ones_the_code_reads(aws: _Aws, request_: Any) -> None:
    _apply(request_)

    config = DynamoDbConfigProvider(SETTINGS)
    assert config.is_tenant_active(TENANT)
    assert config.get_tenant_config(TENANT)["tier"] == "standard"
    authorization = DynamoDbAuthorizationProvider(SETTINGS)
    assert authorization.authorize("svc-gdpr", TENANT, "tenant:purge")
    assert authorization.authorize("client-a", TENANT, "session:create")
    assert not authorization.authorize("client-a", TENANT, "tenant:purge")
    assert authorization.authorize("client-r", TENANT, "review:resolve")

    repository = DynamoDbFlowSpecRepository(SETTINGS)
    resolved = load_flow_spec_registry(repository).resolve(
        tenant_id="acme", country="BO", document_type="CI_BO"
    )
    registry = DynamoDbCapabilityRegistry(SETTINGS)
    for step in resolved.spec.steps:
        chain = registry.resolve_provider(
            TENANT, step.capability.capability, country="BO", document_type="CI_BO"
        )
        assert tuple(p.provider_id for p in chain) == step.provider_chain


def test_a_second_run_changes_nothing(aws: _Aws, request_: Any) -> None:
    _apply(request_)
    before, writes = _snapshot(aws), aws.writes
    assert {c.status for c in seed.build_plan(SETTINGS, request_)} == {seed.SAME}
    assert _apply(request_) == 0
    assert (_snapshot(aws), aws.writes) == (before, writes)


def test_a_manual_change_is_not_overwritten_silently(aws: _Aws, request_: Any) -> None:
    _apply(request_)
    DynamoDbConfigProvider(SETTINGS).put_tenant_config(
        TENANT, {"jurisdiction": "MX", "tier": "standard", "active": False, "nota": "x"}
    )
    DynamoDbAuthorizationProvider(SETTINGS).put_grant("client-a", TENANT, [])
    before = _snapshot(aws)

    plan = seed.build_plan(SETTINGS, request_)
    assert [c.item for c in plan if c.status == seed.DIFFERS] == [
        "TENANT#acme/GRANT#client-a",
        "TENANT#acme/META",
    ]
    with pytest.raises(OnboardingError):
        seed.apply_plan(plan, overwrite=False)
    assert _snapshot(aws) == before

    assert _apply(request_, overwrite=True) == 2
    stored = DynamoDbConfigProvider(SETTINGS).get_tenant_config(TENANT)
    assert stored["active"] is True and stored["nota"] == "x"


def test_a_published_version_is_never_replaced(aws: _Aws, request_: Any) -> None:
    _apply(request_)
    request_.spec_document["metadata"]["description"] = "otra"
    request_.spec_document["resolution"]["priority"] = 101
    before = _snapshot(aws)
    with pytest.raises(OnboardingError):
        _apply(request_, overwrite=True)
    assert _snapshot(aws) == before


def test_the_platform_catalog_is_never_replaced(aws: _Aws, request_: Any) -> None:
    _apply(request_)
    request_.spec_document["metadata"]["version"] = "1.1.0"
    request_.spec_document["resolution"]["countries"] = ["CO"]
    plan = seed.build_plan(SETTINGS, request_)
    assert any(c.status == seed.BLOCKED and c.item.startswith("catálogo") for c in plan)
    assert seed.conflicts(plan, overwrite=True)


def _invalid_spec(request: Any) -> None:
    request.spec_document["steps"][0]["depends_on"] = ["inexistente"]


@pytest.mark.parametrize(
    "change",
    [
        {"tier": "platino"},
        {"jurisdiction": "BO", "decision_issuer": "MIDDLEWARE"},
        {"clients": ()},
        {"clients": ("svc-gdpr",)},
        {"tenant_id": TenantId("otro"), "_spec_tenant": "acme"},
        {"_break_spec": True},
    ],
)
def test_invalid_input_writes_nothing(aws: _Aws, request_: Any, change: dict[str, Any]) -> None:
    fields = {k: v for k, v in change.items() if not k.startswith("_")}
    if "_spec_tenant" in change:
        request_.spec_document["metadata"]["tenant"] = change["_spec_tenant"]
    if "_break_spec" in change:
        _invalid_spec(request_)
    request = seed.dataclasses.replace(request_, **fields)
    with pytest.raises(OnboardingError):
        seed.build_plan(SETTINGS, request)
    assert aws.writes == 0


def _argv(spec: Path, *extra: str) -> list[str]:
    base = "--env dev --region us-east-1 --specs-bucket specs --tenant-id acme"
    rest = "--jurisdiction MX --tier premium --client-id client-a --spec"
    return [*base.split(), *rest.split(), str(spec), *extra]


def test_the_command_line_only_writes_with_apply(
    aws: _Aws,
    flow_spec_document: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(flow_spec_document), encoding="utf-8")

    for extra in ((), ("--dry-run",)):
        assert seed.main(_argv(spec, *extra)) == 0
    assert aws.writes == 0
    output = capsys.readouterr().out
    assert "cognito/clients/client-a/tenant_id" in output
    assert "OG_DEDICATED_KEY_TENANTS" in output

    assert seed.main(_argv(spec, "--apply")) == 0
    assert aws.writes > 0
    assert ("TENANT#acme", "META") in aws.tables["og-dev-core"]
    assert seed.main(_argv(spec, "--apply")) == 0


def test_a_missing_sdk_is_reported_clearly(
    monkeypatch: pytest.MonkeyPatch,
    flow_spec_document: dict[str, Any],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)
    persistence.resource.cache_clear()
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps(flow_spec_document), encoding="utf-8")
    assert seed.main(_argv(spec)) == 2
    assert "aws" in capsys.readouterr().err
