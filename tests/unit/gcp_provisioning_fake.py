"""Doble de Firestore para el alta: el doble común más el tope por transacción y los cortes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from gcp_firestore_fake import FakeFirestore, FakeTransaction


class CutError(Exception):
    """Corte simulado antes o después de confirmar."""


class ProvisioningFirestore(FakeFirestore):
    def __init__(self) -> None:
        super().__init__()
        #: Corta antes de confirmar: no queda nada escrito.
        self.cut_before_commit = False
        #: Corta después de confirmar: se pierde la respuesta.
        self.cut_after_commit = False
        self.commits: list[int] = []
        #: Corta antes de la confirmación que haga este número de orden (desde 0).
        self.cut_at_commit: int | None = None

    def run(self, fn: Callable[[Any], Any], tx: FakeTransaction) -> Any:
        def checked(transaction: FakeTransaction) -> Any:
            result = fn(transaction)
            assert len(transaction.writes) <= 500
            if self.cut_before_commit or (
                transaction.writes and self.cut_at_commit == len(self.commits)
            ):
                raise CutError
            return result

        result = super().run(checked, tx)
        if tx.writes:
            self.commits.append(len(tx.writes))
        if self.cut_after_commit:
            raise CutError
        return result
