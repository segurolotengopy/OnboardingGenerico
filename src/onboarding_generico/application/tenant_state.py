"""Estado operativo de un comercio: si la API puede atender sus trámites (ADR-0024)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from ..domain.value_objects import TenantId
from ..errors import TenantSuspendedError

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

#: Ámbito del almacén de idempotencia donde consta la baja de un comercio. Los resultados sin
#: reserva no llevan caducidad en DynamoDB ni en Firestore.
OFFBOARDING_SCOPE: Final[str] = "offboarding"

#: Estados de la constancia de baja en los que la clave se está destruyendo o ya no existe.
_CLOSED_STATUSES: Final[frozenset[str]] = frozenset({"closing", "completed"})


def assert_tenant_operational(container: Container, tenant_id: TenantId) -> None:
    """Lanza `TenantSuspendedError` si el comercio está suspendido o su baja se está cerrando.

    El orden importa: primero `active` y después la constancia. La purga guarda `closing` y
    recién entonces relee la configuración; así, quien ve al comercio reactivado o bien ve
    también `closing`, o bien la purga ve la reactivación y no destruye la clave.
    """
    if container.config.is_tenant_active(tenant_id):
        record = container.idempotency.result_for(tenant_id, OFFBOARDING_SCOPE, tenant_id.value)
        if record is None or record.get("status") not in _CLOSED_STATUSES:
            return
    raise TenantSuspendedError("el comercio está suspendido", tenant_id=tenant_id.value)


__all__ = ["OFFBOARDING_SCOPE", "assert_tenant_operational"]
