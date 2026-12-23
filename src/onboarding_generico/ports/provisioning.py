"""Puerto de aprovisionamiento: el plano de control de la plataforma.

Separado de los puertos de ejecución para que la API nunca reciba escritura de plataforma. Es la
excepción acotada a ADR-0005 que declara ADR-0020: enumera inquilinos y no recibe `tenant_id`
en cada operación.

Expone operaciones de dominio: una foto completa y un conjunto de cambios con el valor anterior
y el nuevo de cada uno.
"""

from __future__ import annotations

import abc
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..domain.enums import Capability


@dataclass(frozen=True, slots=True)
class PublishedSpec:
    """Una spec publicada: identidad, criterios de resolución y lectura diferida."""

    key: str
    version: str
    resolution: Any
    load: Callable[[], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class CoverageRow:
    """Fila del catálogo: un proveedor cubre una capacidad para un país y un documento."""

    capability: Capability
    provider_id: str
    version: str
    country: str
    document_type: str
    active: bool = True


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    """Cadena de proveedores que un inquilino tiene para una capacidad."""

    primary: str
    fallbacks: tuple[str, ...] = ()

    @property
    def chain(self) -> tuple[str, ...]:
        return (self.primary, *self.fallbacks)


@dataclass(frozen=True, slots=True)
class TenantRecord:
    """Lo guardado de un inquilino."""

    tenant_id: str
    #: `True` si figura en el directorio de inquilinos.
    registered: bool = False
    #: Configuración tal como está guardada; `None` si no tiene ninguna.
    config: Mapping[str, Any] | None = None
    #: Acciones concedidas a cada principal.
    grants: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    bindings: Mapping[Capability, ProviderBinding] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProvisioningSnapshot:
    """Foto completa del plano de control en una revisión."""

    revision: int
    tenants: Mapping[str, TenantRecord] = field(default_factory=dict)
    coverage: tuple[CoverageRow, ...] = ()
    specs: tuple[PublishedSpec, ...] = ()
    #: Mapa cliente de identidad -> inquilino. Lo escribe la infraestructura.
    client_tenants: Mapping[str, str] = field(default_factory=dict)
    #: Identificador no secreto del destino (nube, región y tabla o proyecto): distingue
    #: entornos en la huella y en la salida.
    destination: str = ""
    #: Tamaño máximo en bytes (JSON compacto, UTF-8) de una spec que el destino puede guardar;
    #: `None` si no hay un tope que la simulación deba comprobar.
    max_spec_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class TenantRegistration:
    """Alta en el directorio de inquilinos."""

    tenant_id: str


@dataclass(frozen=True, slots=True)
class TenantConfigChange:
    tenant_id: str
    before: Mapping[str, Any] | None
    after: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class GrantChange:
    tenant_id: str
    principal: str
    before: tuple[str, ...] | None
    after: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BindingChange:
    tenant_id: str
    capability: Capability
    before: ProviderBinding | None
    after: ProviderBinding


@dataclass(frozen=True, slots=True)
class CoverageChange:
    before: CoverageRow | None
    after: CoverageRow


@dataclass(frozen=True, slots=True)
class SpecPublication:
    """Publicación de una versión nueva; el ámbito va en `metadata.tenant` del documento."""

    key: str
    version: str
    content_hash: str
    document: Mapping[str, Any]


ProvisioningChange = (
    TenantRegistration
    | TenantConfigChange
    | GrantChange
    | BindingChange
    | CoverageChange
    | SpecPublication
)


@dataclass(frozen=True, slots=True)
class ProvisioningChangeSet:
    """Cambios aprobados de un plan, con quién los aplica y la huella que se confirmó."""

    actor: str
    plan_hash: str
    changes: tuple[ProvisioningChange, ...]
    #: Motivo del operador para escribir aunque el registro vigente no verifique.
    acknowledged_break: str = ""


@dataclass(frozen=True, slots=True)
class HistoryReport:
    """Resultado de verificar el registro de cambios completo."""

    destination: str
    revision: int
    records: int
    #: Rupturas que un operador aceptó, con su motivo.
    acknowledged: tuple[str, ...] = ()
    #: Lo que no verifica y nadie reconoció.
    problems: tuple[str, ...] = ()


class ProvisioningRepository(abc.ABC):
    """Lectura completa y escritura del plano de control."""

    @abc.abstractmethod
    def snapshot(self) -> ProvisioningSnapshot:
        """Foto coherente de todos los inquilinos, el catálogo y las specs publicadas."""

    @abc.abstractmethod
    def apply(self, changes: ProvisioningChangeSet, *, expected_revision: int) -> int:
        """Aplica los cambios y devuelve la revisión resultante.

        Lanza `ConcurrencyError` si la revisión ya no es `expected_revision` o si algún valor
        anterior no coincide. Lo propio del inquilino se activa todo o nada; las filas de
        catálogo pueden quedar escritas si se corta, y repetir la operación la completa.
        Nunca borra.

        Antes de escribir comprueba el registro de cambios de la revisión vigente y, si no
        verifica, lanza `IntegrityError` salvo que `changes.acknowledged_break` traiga el motivo.
        """

    @abc.abstractmethod
    def verify_history(self) -> HistoryReport:
        """Verifica el registro de cambios completo. No escribe."""


__all__ = [
    "BindingChange",
    "CoverageChange",
    "CoverageRow",
    "GrantChange",
    "HistoryReport",
    "ProviderBinding",
    "ProvisioningChange",
    "ProvisioningChangeSet",
    "ProvisioningRepository",
    "ProvisioningSnapshot",
    "PublishedSpec",
    "SpecPublication",
    "TenantConfigChange",
    "TenantRecord",
    "TenantRegistration",
]
