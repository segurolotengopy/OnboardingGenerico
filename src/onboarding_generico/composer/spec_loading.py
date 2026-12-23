"""Carga del registro de flujos desde las specs publicadas, aislando las defectuosas.

Una spec corrupta o ambigua de un inquilino no puede impedir que el proceso arranque para
todos. Se omite, se registra (sin datos personales) y el error sale al resolver un flujo que
esa spec habría atendido: nunca se sustituye en silencio por otra.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..errors import NoApplicableFlowSpecError, OnboardingError
from ..observability import get_logger
from ..ports.provisioning import PublishedSpec
from .registry import GLOBAL_TENANT, FlowSpecRegistry, ResolvedSpec, parse_semver
from .spec import FlowSpec, ResolutionSpec

_logger = get_logger("composer.spec_loading")


@dataclass(frozen=True, slots=True)
class _Broken:
    tenant: str
    name: str
    version: str
    #: `None` si no se conocen los criterios: entonces bloquea todo el ámbito del inquilino.
    resolution: ResolutionSpec | None
    error: Exception


class QuarantiningRegistry(FlowSpecRegistry):
    """Registro que recuerda las specs omitidas y falla donde habrían aplicado."""

    __slots__ = ("_broken",)

    def __init__(self) -> None:
        super().__init__()
        self._broken: list[_Broken] = []

    def quarantine(self, entry: PublishedSpec, error: Exception) -> None:
        tenant, _, name = entry.key.partition(":")
        self._broken.append(
            _Broken(tenant, name, entry.version, _resolution(entry.resolution), error)
        )
        _logger.error(
            "especificación de flujo omitida",
            tenant_id=tenant,
            flow=name,
            version=entry.version,
            error_code=getattr(error, "code", type(error).__name__),
        )

    def resolve(
        self, *, tenant_id: str, country: str, document_type: str, tier: str = "IAL2"
    ) -> ResolvedSpec:
        # El resultado de la resolución normal es una especificación o el error de que
        # ninguna aplica: se conserva tal cual para devolverlo o relanzarlo al final.
        outcome: ResolvedSpec | NoApplicableFlowSpecError
        try:
            outcome = super().resolve(
                tenant_id=tenant_id, country=country, document_type=document_type, tier=tier
            )
        except NoApplicableFlowSpecError as exc:
            outcome = exc
        best = outcome if isinstance(outcome, ResolvedSpec) else None
        for broken in self._broken:
            if broken.tenant not in {tenant_id, GLOBAL_TENANT}:
                continue
            if broken.resolution is not None and not broken.resolution.matches(
                country=country, document_type=document_type, tier=tier
            ):
                continue
            if best is not None:
                if broken.tenant == GLOBAL_TENANT and best.tenant_scoped:
                    continue
                if (best.spec.tenant, best.spec.name) == (broken.tenant, broken.name) and (
                    parse_semver(best.spec.version) > parse_semver(broken.version)
                ):
                    continue
            raise broken.error.with_traceback(None)
        if isinstance(outcome, NoApplicableFlowSpecError):
            raise outcome
        return outcome


def _resolution(raw: Any) -> ResolutionSpec | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return ResolutionSpec(
            countries=tuple(raw["countries"]),
            document_types=tuple(raw["document_types"]),
            tiers=tuple(raw["tiers"]),
        )
    except (KeyError, TypeError):
        return None


def publication_order(entry: PublishedSpec) -> str:
    """Orden de carga de las specs: el de la clave de sus objetos en S3.

    De dos specs ambiguas se omite la segunda, así que la simulación del alta y la ejecución, en
    cualquier nube, tienen que recorrerlas igual. No depende del orden que devuelva el almacén.
    """
    return f"{entry.key}/{entry.version}/"


def load_published_specs(entries: Iterable[PublishedSpec]) -> QuarantiningRegistry:
    """Publica cada spec por separado, en `publication_order`.

    Los errores del almacén sí se propagan.
    """
    registry = QuarantiningRegistry()
    for entry in sorted(entries, key=publication_order):
        try:
            registry.publish(FlowSpec.parse(entry.load()))
        except (OnboardingError, ValueError, KeyError, TypeError, AttributeError) as exc:
            registry.quarantine(entry, exc)
    return registry


__all__ = ["QuarantiningRegistry", "load_published_specs", "publication_order"]
