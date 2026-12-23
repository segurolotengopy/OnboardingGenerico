"""Extiende el Firestore falso con borrado en transacción y conflicto de concurrencia.

El doble común aplica las escrituras aunque otro escritor haya confirmado en medio; el
servicio real no lo permite: aquí esa transacción se reejecuta.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from gcp_firestore_fake import Aborted, AlreadyExists, FakeFirestore, FakeTransaction, Ref


class _Transaction(FakeTransaction):
    def __init__(self, db: FakeFirestore) -> None:
        super().__init__(db)
        self.deletes: list[Ref] = []

    def delete(self, ref: Ref) -> None:
        self.writes.append((ref, {}))
        self.deletes.append(ref)


class TransactionalFirestore(FakeFirestore):
    def transaction(self) -> _Transaction:
        return _Transaction(self)

    def run(self, fn: Callable[[Any], Any], tx: FakeTransaction) -> Any:
        assert isinstance(tx, _Transaction)
        for _ in range(3):
            self.runs += 1
            tx.writes, tx.deletes, tx.created = [], [], set()
            before = copy.deepcopy(self.docs)
            result = fn(tx)
            if self.before_commit is not None:
                hook, self.before_commit = self.before_commit, None
                hook()  # otro escritor confirma antes que esta transacción
            if self.always_abort or any(
                self.docs.get(ref.path) != before.get(ref.path) for ref, _ in tx.writes
            ):
                continue
            if any(path in self.docs for path in tx.created):
                raise AlreadyExists("create sobre un documento existente")
            deleted = {ref.path for ref in tx.deletes}
            for ref, data in tx.writes:
                if ref.path in deleted:
                    self.docs.pop(ref.path, None)
                else:
                    self.docs[ref.path] = copy.deepcopy(data)
            return result
        error = ValueError("exceeded 3 attempts")
        error.__cause__ = Aborted()
        raise error
