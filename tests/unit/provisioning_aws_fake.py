"""Doble de DynamoDB y S3 para el plano de control: condiciones, transacciones y cortes."""

from __future__ import annotations

import copy
from io import BytesIO
from typing import Any

import pytest

from onboarding_generico.adapters.aws import persistence, provisioning, tenant_config


class AwsError(Exception):
    def __init__(self, code: str, reasons: list[str] | None = None) -> None:
        super().__init__(code)
        self.response: dict[str, Any] = {"Error": {"Code": code}}
        if reasons is not None:
            self.response["CancellationReasons"] = [{"Code": r} for r in reasons]


class CutError(Exception):
    """Corte simulado antes de una escritura."""


def _plain(value: dict[str, Any]) -> Any:
    ((kind, raw),) = value.items()
    if kind == "M":
        return {k: _plain(v) for k, v in raw.items()}
    if kind == "L":
        return [_plain(v) for v in raw]
    if kind == "N":
        return int(raw)
    return None if kind == "NULL" else raw


def _item(typed: dict[str, Any]) -> dict[str, Any]:
    return {k: _plain(v) for k, v in typed.items()}


def _holds(current: dict[str, Any] | None, operation: dict[str, Any]) -> bool:
    condition = operation.get("ConditionExpression")
    if condition is None:
        return True
    if condition == "attribute_not_exists(SK)":
        return current is None
    names = operation["ExpressionAttributeNames"]
    values = _item(operation["ExpressionAttributeValues"])
    pairs = [clause.split(" = ") for clause in condition.split(" AND ")]
    return current is not None and all(current.get(names[n]) == values[v] for n, v in pairs)


class _Table:
    def __init__(self, items: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.items = items

    def get_item(self, **kw: Any) -> dict[str, Any]:
        item = self.items.get((kw["Key"]["PK"], kw["Key"]["SK"]))
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, **kw: Any) -> None:
        item = kw["Item"]
        key = (item["PK"], item["SK"])
        if kw.get("ConditionExpression") == "attribute_not_exists(SK)" and key in self.items:
            raise AwsError("ConditionalCheckFailedException")
        self.items[key] = copy.deepcopy(item)

    def query(self, **kw: Any) -> dict[str, Any]:
        """Páginas de dos ítems para ejercitar la paginación."""
        values = kw["ExpressionAttributeValues"]
        keys = sorted(
            key
            for key in self.items
            if key[0] == values[":pk"] and key[1].startswith(values.get(":prefix", ""))
        )
        if not kw.get("ScanIndexForward", True):
            keys.reverse()
        if "Limit" in kw:
            keys = keys[: kw["Limit"]]
        if "ExclusiveStartKey" in kw:
            keys = [k for k in keys if k > tuple(kw["ExclusiveStartKey"])]
        response: dict[str, Any] = {"Items": [copy.deepcopy(self.items[k]) for k in keys[:2]]}
        if len(keys) > 2:
            response["LastEvaluatedKey"] = keys[1]
        return response


class Aws:
    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        self.objects: dict[str, bytes] = {}
        self.transactions: list[int] = []
        self.writes = 0
        #: Número de escritura (desde 0) en la que se corta.
        self.cut_at: int | None = None

    def bind_client(self, client_id: str, tenant_id: str) -> None:
        sort = f"KEY#cognito/clients/{client_id}/tenant_id"
        self.Table("og-dev-core").items["PLATFORM#CONFIG", sort] = {
            "PK": "PLATFORM#CONFIG",
            "SK": sort,
            "value": tenant_id,
        }

    def Table(self, name: str) -> _Table:  # noqa: N802 - nombre de la API de boto3
        return _Table(self.tables.setdefault(name, {}))

    def _write(self) -> None:
        if self.cut_at == self.writes:
            raise CutError
        self.writes += 1

    def put_object(self, **kw: Any) -> None:
        self._write()
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, **kw: Any) -> dict[str, Any]:
        if kw["Key"] not in self.objects:
            raise AwsError("NoSuchKey")
        return {"Body": BytesIO(self.objects[kw["Key"]])}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        return {"Contents": [{"Key": k} for k in sorted(self.objects)]}

    def transact_write_items(self, **kw: Any) -> None:
        operations = [next(iter(entry.items())) for entry in kw["TransactItems"]]
        assert len(operations) <= 100
        reasons: list[str] = []
        planned: list[tuple[_Table, tuple[str, str], dict[str, Any]]] = []
        for kind, operation in operations:
            table = self.Table(operation["TableName"])
            data = _item(operation["Item" if kind == "Put" else "Key"])
            key = (data["PK"], data["SK"])
            current = table.items.get(key)
            ok = _holds(current, operation)
            reasons.append("None" if ok else "ConditionalCheckFailed")
            if not ok:
                continue
            if kind == "Update":
                assert operation["UpdateExpression"] == "SET #n = :n"
                name = operation["ExpressionAttributeNames"]["#n"]
                value = _plain(operation["ExpressionAttributeValues"][":n"])
                data = {**(current or {}), name: value}
            planned.append((table, key, data))
        if "ConditionalCheckFailed" in reasons:
            raise AwsError("TransactionCanceledException", reasons)
        self._write()
        self.transactions.append(len(operations))
        for table, key, data in planned:
            table.items[key] = data


def install(monkeypatch: pytest.MonkeyPatch) -> Aws:
    fake = Aws()
    for module in (persistence, provisioning, tenant_config):
        monkeypatch.setattr(module, "resource", lambda service, region: fake)
    for module in (persistence, provisioning):
        monkeypatch.setattr(module, "client", lambda service, region: fake)
    return fake
