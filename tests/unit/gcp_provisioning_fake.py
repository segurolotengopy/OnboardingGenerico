"""Doble de Firestore para el alta: el doble común más límites de la transacción y cortes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gcp_firestore_fake import FakeFirestore, FakeTransaction


class CutError(Exception):
    """Corte simulado antes o después de confirmar."""


def _reject_nested_arrays(value: Any) -> None:
    """Firestore no admite un arreglo directamente dentro de otro."""
    if isinstance(value, dict):
        for inner in value.values():
            _reject_nested_arrays(inner)
    elif isinstance(value, list):
        if any(isinstance(inner, list) for inner in value):
            raise ValueError("Firestore no admite arreglos anidados")
        for inner in value:
            _reject_nested_arrays(inner)


class ProvisioningFirestore(FakeFirestore):
    def __init__(self) -> None:
        super().__init__()
        #: Corta antes de confirmar: no queda nada escrito.
        self.cut_before_commit = False
        #: Corta después de confirmar: se pierde la respuesta.
        self.cut_after_commit = False
        self.commits: list[int] = []

    def run(self, fn: Callable[[Any], Any], tx: FakeTransaction) -> Any:
        def checked(transaction: FakeTransaction) -> Any:
            result = fn(transaction)
            assert len(transaction.writes) <= 500
            for _, data in transaction.writes:
                _reject_nested_arrays(data)
            if self.cut_before_commit:
                raise CutError
            return result

        result = super().run(checked, tx)
        if tx.writes:
            self.commits.append(len(tx.writes))
        if self.cut_after_commit:
            raise CutError
        return result
