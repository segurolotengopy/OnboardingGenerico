"""Configuración, autorización y revisión humana persistidas en AWS (dobles sin `boto3`)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from onboarding_generico.adapters.aws import human_review, persistence, tenant_config
from onboarding_generico.adapters.aws.human_review import DynamoDbHumanReview
from onboarding_generico.adapters.aws.tenant_config import (
    DynamoDbAuthorizationProvider,
    DynamoDbConfigProvider,
)
from onboarding_generico.adapters.inmemory import InMemoryHumanReview
from onboarding_generico.config import Settings
from onboarding_generico.container import build_aws_container
from onboarding_generico.domain.enums import DecisionIssuer, DecisionOutcome
from onboarding_generico.domain.value_objects import ObjectRef, SessionId, TenantId
from onboarding_generico.errors import (
    AuthorizationError,
    ConcurrencyError,
    ConfigurationError,
    DomainError,
    TenantIsolationError,
)
from onboarding_generico.ports.human_review import HumanReviewPort

TENANT = TenantId("acme")
OTHER = TenantId("otro")
SESSION = SessionId("a" * 32)


class _ClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class _Table:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": dict(item)} if item else {}

    def put_item(self, **kw: Any) -> None:
        item = kw["Item"]
        assert not any(isinstance(v, float) for v in item.values())
        key = (item["PK"], item["SK"])
        current = self.items.get(key)
        condition = kw.get("ConditionExpression")
        failed = condition == "attribute_not_exists(SK)" and current is not None
        if condition is not None and condition.startswith("#v = :v"):
            values = kw["ExpressionAttributeValues"]
            failed = current is None or current["version"] != values[":v"]
            if condition.endswith(" AND #a = :a"):
                failed = failed or current is None or current.get("assigned_to") != values[":a"]
        if failed:
            raise _ClientError("ConditionalCheckFailedException")
        self.items[key] = dict(item)

    def delete_item(self, **kw: Any) -> None:
        self.items.pop((kw["Key"]["PK"], kw["Key"]["SK"]), None)

    def query(self, **kw: Any) -> dict[str, Any]:
        if "IndexName" not in kw:
            values = kw["ExpressionAttributeValues"]
            keys = sorted(
                key
                for key in self.items
                if key[0] == values[":pk"] and key[1].startswith(values[":prefix"])
            )
            return {"Items": [{"SK": sk} for _, sk in keys]}
        assert kw["IndexName"] == "GSI1"
        pk = kw["ExpressionAttributeValues"][":pk"]
        rows = sorted(
            (i for i in self.items.values() if i.get("GSI1PK") == pk), key=lambda i: i["GSI1SK"]
        )
        if kw.get("Select") == "COUNT":
            return {"Count": len(rows)}
        return {"Items": [{"PK": r["PK"], "SK": r["SK"]} for r in rows]}


class _Resource:
    def __init__(self) -> None:
        self.table = _Table()

    def Table(self, name: str) -> _Table:  # noqa: N802 - nombre de la API de boto3
        return self.table


@pytest.fixture()
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    fake = _Resource()
    for module in (tenant_config, human_review, persistence):
        monkeypatch.setattr(module, "resource", lambda service, region: fake)
    return fake.table


def test_tenant_config_round_trip_and_unknown_tenant(table: _Table) -> None:
    config = DynamoDbConfigProvider(Settings())
    assert not config.is_tenant_active(TENANT)
    with pytest.raises(ConfigurationError):
        config.get_tenant_config(TENANT)
    config.put_tenant_config(TENANT, {"jurisdiction": "BO", "thresholds": {"liveness_min": 0.95}})
    assert config.is_tenant_active(TENANT)
    assert config.get_thresholds(TENANT) == {"liveness_min": 0.95}
    assert config.get_decision_issuer(TENANT) is DecisionIssuer.SIGNALS_ONLY
    assert not config.is_tenant_active(OTHER)
    assert config.get("clave", "x") == "x"


def test_bolivia_cannot_delegate_the_decision(table: _Table) -> None:
    config = DynamoDbConfigProvider(Settings())
    config.put_tenant_config(TENANT, {"jurisdiction": "BO", "decision_issuer": "MIDDLEWARE"})
    with pytest.raises(ConfigurationError):
        config.get_decision_issuer(TENANT)


def test_grants_are_per_tenant_and_per_principal(table: _Table) -> None:
    authorization = DynamoDbAuthorizationProvider(Settings())
    authorization.put_grant("svc", TENANT, ["session:create"])
    assert authorization.authorize("svc", TENANT, "session:create")
    assert not authorization.authorize("svc", TENANT, "tenant:purge")
    assert not authorization.authorize("svc", OTHER, "session:create")
    assert not authorization.authorize("otro-svc", TENANT, "session:create")
    with pytest.raises(AuthorizationError):
        authorization.assert_authorized("svc", OTHER, "session:create")
    with pytest.raises(ConfigurationError):
        authorization.put_grant("svc", TENANT, ["inventada"])


def test_an_item_of_another_tenant_is_rejected_on_read(table: _Table) -> None:
    DynamoDbAuthorizationProvider(Settings()).put_grant("svc", OTHER, ["session:create"])
    item = table.items.pop(("TENANT#otro", "GRANT#svc"))
    table.items[("TENANT#acme", "GRANT#svc")] = item
    with pytest.raises(TenantIsolationError):
        DynamoDbAuthorizationProvider(Settings()).authorize("svc", TENANT, "session:create")


@pytest.fixture(params=["memoria", "dynamodb"])
def review(request: pytest.FixtureRequest, table: _Table) -> HumanReviewPort:
    if request.param == "memoria":
        return InMemoryHumanReview()
    return DynamoDbHumanReview(Settings())


def test_review_cycle(review: HumanReviewPort) -> None:
    ref = ObjectRef.build(scheme="s3", bucket="b", key="tenants/acme/x", sha256="a" * 64)
    low = review.open_case(TENANT, SESSION, reasons=["R1"], priority=10)
    high = review.open_case(TENANT, SESSION, reasons=["R2"], priority=90, artifacts=[ref])
    assert review.get_case(OTHER, low.case_id) is None
    assert review.next_case(OTHER, "ana") is None

    taken = review.next_case(TENANT, "ana")
    assert taken is not None and taken.case_id == high.case_id
    assert (taken.state, taken.assigned_to, taken.artifacts) == ("IN_REVIEW", "ana", (ref,))
    assert review.release_case(TENANT, high.case_id).assigned_to is None
    again = review.next_case(TENANT, "ana")
    assert again is not None and again.case_id == high.case_id
    review.resolve(TENANT, high.case_id, outcome=DecisionOutcome.APPROVED, reviewer="ana")
    with pytest.raises(DomainError):
        review.resolve(TENANT, high.case_id, outcome=DecisionOutcome.REJECTED, reviewer="bea")
    assert dict(review.pending_count(TENANT)) == {"PENDING_REVIEW": 1, "RESOLVED": 1}


def test_a_resolved_case_cannot_be_released(table: _Table) -> None:
    review = DynamoDbHumanReview(Settings())
    case = review.open_case(TENANT, SESSION, reasons=["R1"])
    review.next_case(TENANT, "ana")
    review.resolve(TENANT, case.case_id, outcome=DecisionOutcome.APPROVED, reviewer="ana")
    with pytest.raises(DomainError):
        review.release_case(TENANT, case.case_id)


def test_a_stale_write_does_not_overwrite_the_case(table: _Table) -> None:
    review = DynamoDbHumanReview(Settings())
    case = review.open_case(TENANT, SESSION, reasons=["R1"])
    review.next_case(TENANT, "ana")
    with pytest.raises(ConcurrencyError):
        review._write(case, version=2)


def test_the_aws_container_uses_the_persisted_adapters() -> None:
    arn = "arn:aws:kms:us-east-1:111122223333:key/11111111-2222-3333-4444-555555555555"
    settings = Settings(cloud_provider="aws", storage_kms_key_arn=arn)
    container = build_aws_container(settings)
    described = container.describe()
    assert container.mrz._ocr is container.ocr  # type: ignore[attr-defined]
    assert described["config"] == "DynamoDbConfigProvider"
    assert described["authorization"] == "DynamoDbAuthorizationProvider"
    assert described["human_review"] == "DynamoDbHumanReview"
    assert described["keys"] == "KmsBranchKeyProvider"
    assert described["cipher"] == "AesGcmFieldCipher"


@pytest.mark.parametrize(
    "actions",
    ["tenant:purge-disabled", "tenant:purge", {"tenant:purge": False}, ["tenant:purge", 1], None],
)
def test_a_malformed_grant_grants_nothing(table: _Table, actions: Any) -> None:
    authorization = DynamoDbAuthorizationProvider(Settings())
    authorization.put_grant("svc", TENANT, ["tenant:purge"])
    table.items[("TENANT#acme", "GRANT#svc")]["actions"] = actions
    assert not authorization.authorize("svc", TENANT, "tenant:purge")


def test_a_string_set_grant_is_accepted(table: _Table) -> None:
    authorization = DynamoDbAuthorizationProvider(Settings())
    authorization.put_grant("svc", TENANT, [])
    table.items[("TENANT#acme", "GRANT#svc")]["actions"] = {"tenant:purge"}
    assert authorization.authorize("svc", TENANT, "tenant:purge")


@pytest.mark.parametrize("active", ["false", "true", 1, None, False])
def test_only_a_real_true_keeps_a_tenant_active(table: _Table, active: Any) -> None:
    config = DynamoDbConfigProvider(Settings())
    config.put_tenant_config(TENANT, {"active": active})
    assert not config.is_tenant_active(TENANT)


def test_only_the_assignee_resolves_even_if_the_read_was_stale(table: _Table) -> None:
    review = DynamoDbHumanReview(Settings())
    case = review.open_case(TENANT, SESSION, reasons=["R1"])
    with pytest.raises(DomainError):  # todavía sin asignar
        review.resolve(TENANT, case.case_id, outcome=DecisionOutcome.APPROVED, reviewer="ana")
    review.next_case(TENANT, "ana")
    with pytest.raises(DomainError):
        review.resolve(TENANT, case.case_id, outcome=DecisionOutcome.APPROVED, reviewer="bea")
    # La condición de escritura rechaza un asignado distinto aunque la versión coincida.
    stored = table.items[("TENANT#acme", f"REVIEW#{case.case_id}")]
    stored["assigned_to"] = "bea"
    with pytest.raises(ConcurrencyError):
        review.resolve(TENANT, case.case_id, outcome=DecisionOutcome.APPROVED, reviewer="ana")


def test_discarding_a_session_removes_its_cases_only(review: HumanReviewPort) -> None:
    other = SessionId("b" * 32)
    mine = review.open_case(TENANT, SESSION, reasons=["R1"])
    kept = review.open_case(TENANT, other, reasons=["R1"])
    assert review.discard_session_cases(OTHER, SESSION) == 0
    assert review.discard_session_cases(TENANT, SESSION) == 1
    assert review.discard_session_cases(TENANT, SESSION) == 0
    assert review.get_case(TENANT, mine.case_id) is None
    assert review.get_case(TENANT, kept.case_id) is not None


def test_discarding_one_case_keeps_the_others_of_the_session(review: HumanReviewPort) -> None:
    mine = review.open_case(TENANT, SESSION, reasons=["R1"])
    kept = review.open_case(TENANT, SESSION, reasons=["R1"])
    review.discard_case(OTHER, mine.case_id)
    assert review.get_case(TENANT, mine.case_id) is not None
    review.discard_case(TENANT, mine.case_id)
    review.discard_case(TENANT, mine.case_id)
    assert review.get_case(TENANT, mine.case_id) is None
    assert review.get_case(TENANT, kept.case_id) is not None


@pytest.mark.parametrize("tier", ["premiun", "dedicado ", "", 1, ["premium"]])
def test_an_unknown_tier_is_a_configuration_error(table: _Table, tier: Any) -> None:
    config = DynamoDbConfigProvider(Settings())
    with pytest.raises(ConfigurationError):
        config.put_tenant_config(TENANT, {"tier": tier})
    config.put_tenant_config(TENANT, {"tier": "DEDICADO"})
    table.items[("TENANT#acme", "META")]["config"] = json.dumps({"tier": tier})
    with pytest.raises(ConfigurationError):
        config.get_tenant_config(TENANT)


@pytest.mark.parametrize("jurisdiction", ["bo", " BO ", "Bo\t"])
def test_bolivia_rule_ignores_case_and_spaces(table: _Table, jurisdiction: str) -> None:
    config = DynamoDbConfigProvider(Settings())
    config.put_tenant_config(
        TENANT, {"jurisdiction": jurisdiction, "decision_issuer": "MIDDLEWARE"}
    )
    with pytest.raises(ConfigurationError):
        config.get_decision_issuer(TENANT)


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        (False, False),
        (True, True),
        (0, True),
        (0.0, True),
        ("0", True),
        ("false", True),
        (None, True),
        ([], True),
    ],
)
def test_only_a_real_false_turns_off_the_mrz_requirement(
    table: _Table, stored: Any, expected: bool
) -> None:
    config = DynamoDbConfigProvider(Settings())
    config.put_tenant_config(TENANT, {"thresholds": {"require_mrz": stored}})
    assert config.get_thresholds(TENANT)["require_mrz"] is expected
