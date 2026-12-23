"""Registro de flujos de AWS: carga las specs publicadas con `composer.spec_loading`."""

from __future__ import annotations

from ...composer.registry import FlowSpecRegistry
from ...composer.spec_loading import QuarantiningRegistry, load_published_specs
from .persistence import DynamoDbFlowSpecRepository


def load_flow_spec_registry(repository: DynamoDbFlowSpecRepository) -> FlowSpecRegistry:
    """Publica cada spec por separado. Los errores del servicio de AWS sí se propagan."""
    return load_published_specs(repository.published())


__all__ = ["QuarantiningRegistry", "load_flow_spec_registry"]
