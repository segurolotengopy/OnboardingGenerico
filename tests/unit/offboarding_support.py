"""Utilidades de prueba de la baja: suspender el comercio y dar antigüedad al pedido."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from onboarding_generico.application.purge_tenant_data import OFFBOARDING_SCOPE
from onboarding_generico.container import Container
from onboarding_generico.domain.value_objects import TenantId

SUSPENSION = "r1"


def suspend(container: Container, tenant: TenantId, suspension_id: str = SUSPENSION) -> None:
    """Suspende conservando el resto de la configuración del comercio."""
    config = dict(container.config.get_tenant_config(tenant))
    container.config.register_tenant(  # type: ignore[attr-defined]
        tenant, {**config, "active": False, "suspension_id": suspension_id}
    )


def reactivate(container: Container, tenant: TenantId) -> None:
    config = dict(container.config.get_tenant_config(tenant))
    config.pop("suspension_id", None)
    container.config.register_tenant(tenant, {**config, "active": True})  # type: ignore[attr-defined]


def requested_long_ago(
    container: Container, tenant: TenantId, suspension_id: str = SUSPENSION
) -> None:
    """Deja constancia de una baja pedida hace 3 horas: la pasada siguiente puede cerrarla."""
    container.idempotency.record_result(
        tenant,
        OFFBOARDING_SCOPE,
        tenant.value,
        {
            "status": "pending",
            "suspension_id": suspension_id,
            "requested_at": (datetime.now(UTC) - timedelta(hours=3)).isoformat(),
        },
    )
