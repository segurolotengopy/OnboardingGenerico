"""Lo que comparten los adaptadores de aprovisionamiento (ADR-0020). Sin SDK de nube.

El formato del registro de cambios y su huella es el mismo en todas las nubes.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any

from ..domain.tenancy import PUBLIC_CONFIG_FIELDS
from ..errors import OnboardingError
from ..ports.provisioning import (
    ProvisioningChange,
    PublishedSpec,
    SpecPublication,
    TenantConfigChange,
)


def record_digest(record: Mapping[str, Any]) -> str:
    """Hash de un registro de cambio sin su propio `change_hash`."""
    encoded = json.dumps(dict(record), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def break_reason(stored: object) -> str | None:
    """Motivo guardado de una ruptura reconocida; `None` si el `chain_break` no se puede leer."""
    try:
        document = json.loads(str(stored))
    except (ValueError, RecursionError):
        return None
    return str(document.get("reason", "")) if isinstance(document, Mapping) else None


def materialized(entry: PublishedSpec) -> PublishedSpec:
    """Lee el documento una sola vez; un fallo de la spec se repite en cada lectura."""
    try:
        document = entry.load()
    except (OnboardingError, ValueError, KeyError, TypeError, AttributeError) as exc:
        failure = exc

        def load() -> Mapping[str, Any]:
            raise failure.with_traceback(None)

    else:

        def load() -> Mapping[str, Any]:
            return document

    return PublishedSpec(entry.key, entry.version, entry.resolution, load)


def change_summary(change: ProvisioningChange) -> dict[str, Any]:
    """Lo que queda en el registro: identidades, versiones y valores; nunca el documento."""
    if isinstance(change, SpecPublication):
        return {
            "type": type(change).__name__,
            "key": change.key,
            "version": change.version,
            "content_hash": change.content_hash,
        }
    if isinstance(change, TenantConfigChange):
        before = change.before or {}
        differing = sorted(
            name
            for name in set(before) | set(change.after)
            if before.get(name) != change.after.get(name)
        )
        public = [name for name in differing if name in PUBLIC_CONFIG_FIELDS]
        return {
            "type": type(change).__name__,
            "tenant_id": change.tenant_id,
            # De lo que no es un campo conocido queda solo el nombre.
            "fields": differing,
            "before": {name: before.get(name) for name in public},
            "after": {name: change.after.get(name) for name in public},
        }
    return {"type": type(change).__name__, **asdict(change)}


__all__ = ["break_reason", "change_summary", "materialized", "record_digest"]
