"""Plano de control en memoria, para pruebas y desarrollo local."""

from __future__ import annotations

import copy
import threading
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ...domain.value_objects import TenantId
from ...errors import ConcurrencyError, ValidationError
from ...ports.provisioning import (
    BindingChange,
    CoverageChange,
    CoverageRow,
    GrantChange,
    HistoryReport,
    ProvisioningChange,
    ProvisioningChangeSet,
    ProvisioningRepository,
    ProvisioningSnapshot,
    PublishedSpec,
    SpecPublication,
    TenantConfigChange,
    TenantRecord,
    TenantRegistration,
)

_Coverage = dict[tuple[str, str, str, str, str], CoverageRow]


class InMemoryProvisioningRepository(ProvisioningRepository):
    """Mismo contrato que el de AWS: revisión, valor anterior y todo o nada."""

    __slots__ = ("_clients", "_coverage", "_lock", "_revision", "_specs", "_tenants", "log")

    def __init__(self, client_tenants: Mapping[str, str] | None = None) -> None:
        self._clients: dict[str, str] = dict(client_tenants or {})
        self._tenants: dict[str, TenantRecord] = {}
        self._coverage: _Coverage = {}
        self._specs: dict[tuple[str, str], PublishedSpec] = {}
        self._revision = 0
        self._lock = threading.RLock()
        #: Conjuntos de cambios aplicados, solo de agregado.
        self.log: list[ProvisioningChangeSet] = []

    def bind_client(self, client_id: str, tenant_id: TenantId) -> None:
        """Lo que en la nube escribe la infraestructura."""
        with self._lock:
            self._clients[client_id] = tenant_id.value

    def snapshot(self) -> ProvisioningSnapshot:
        with self._lock:
            tenants = dict(self._tenants)
            scopes = {key.split(":", 1)[0] for key, _ in self._specs} - {"GLOBAL"}
            for tenant_id in set(self._clients.values()) | scopes:
                tenants.setdefault(tenant_id, TenantRecord(tenant_id))
            return ProvisioningSnapshot(
                revision=self._revision,
                tenants=tenants,
                coverage=tuple(self._coverage.values()),
                specs=tuple(self._specs.values()),
                client_tenants=dict(self._clients),
                destination="inmemory",
            )

    def verify_history(self) -> HistoryReport:
        """En memoria no hay nada que alterar por fuera: solo se cuentan los cambios."""
        with self._lock:
            return HistoryReport("inmemory", self._revision, len(self.log))

    def apply(self, changes: ProvisioningChangeSet, *, expected_revision: int) -> int:
        if changes.acknowledged_break:
            raise ValidationError(
                "no hay ninguna ruptura del registro que reconocer",
                field="acknowledge_chain_break",
            )
        with self._lock:
            if self._revision != expected_revision:
                raise ConcurrencyError("la revisión cambió: vuelva a simular")
            tenants = dict(self._tenants)
            coverage = dict(self._coverage)
            specs = dict(self._specs)
            for change in changes.changes:
                _apply(change, tenants, coverage, specs)
            self._tenants, self._coverage, self._specs = tenants, coverage, specs
            self._revision += 1
            self.log.append(changes)
            return self._revision


def _expect(current: Any, before: Any) -> None:
    if current != before:
        raise ConcurrencyError("un valor cambió desde la simulación: vuelva a simular")


def _apply(
    change: ProvisioningChange,
    tenants: dict[str, TenantRecord],
    coverage: _Coverage,
    specs: dict[tuple[str, str], PublishedSpec],
) -> None:
    if isinstance(change, CoverageChange):
        row = change.after
        identity = (
            str(row.capability),
            row.provider_id,
            row.country,
            row.document_type,
            row.version,
        )
        _expect(coverage.get(identity), change.before)
        coverage[identity] = row
        return
    if isinstance(change, SpecPublication):
        _expect(specs.get((change.key, change.version)), None)
        document = copy.deepcopy(dict(change.document))
        specs[change.key, change.version] = PublishedSpec(
            key=change.key,
            version=change.version,
            resolution=document["resolution"],
            load=lambda: document,
        )
        return
    record = tenants.get(change.tenant_id) or TenantRecord(change.tenant_id)
    if isinstance(change, TenantRegistration):
        _expect(record.registered, False)
        record = replace(record, registered=True)
    elif isinstance(change, TenantConfigChange):
        _expect(record.config, change.before)
        record = replace(record, config=copy.deepcopy(dict(change.after)))
    elif isinstance(change, GrantChange):
        _expect(record.grants.get(change.principal), change.before)
        record = replace(record, grants={**record.grants, change.principal: change.after})
    elif isinstance(change, BindingChange):
        _expect(record.bindings.get(change.capability), change.before)
        record = replace(record, bindings={**record.bindings, change.capability: change.after})
    tenants[change.tenant_id] = record


__all__ = ["InMemoryProvisioningRepository"]
