"""Extiende el doble compartido de Firestore con lo que necesita la cola de revisión.

Agrega consultas ordenadas por varios campos (también dentro de una transacción) y rechaza una
consulta sin índice declarado. Las transacciones y sus conflictos son los del doble común.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from typing import Any

from gcp_firestore_fake import (
    Collection,
    FakeFirestore,
    FakeTransaction,
    Ref,
    Snapshot,
)

#: El índice `reviews_queue` de Terraform, después del filtro `state ==`.
_QUEUE_ORDER = [("priority", "DESCENDING"), ("created_at", "ASCENDING")]


class ReviewRef(Ref):
    def collection(self, name: str) -> ReviewCollection:
        return ReviewCollection(self._db, f"{self.path}/{name}")


class ReviewCollection(Collection):
    def __init__(self, db: FakeFirestore, path: str) -> None:
        super().__init__(db, path)
        self._orders: list[tuple[str, str]] = []

    def document(self, doc_id: str) -> ReviewRef:
        assert doc_id and "/" not in doc_id, "identificador de documento no válido"
        return ReviewRef(self._db, f"{self._path}/{doc_id}")

    def order_by(self, field: str, direction: str = "ASCENDING") -> ReviewCollection:
        assert direction in ("ASCENDING", "DESCENDING")
        self._orders.append((field, direction))
        return self

    def stream(self, transaction: FakeTransaction | None = None) -> Iterator[Snapshot]:
        if transaction is not None:
            transaction.note_read()
        if self._orders:
            assert [f for f, _, _ in self._filters] == ["state"] and self._orders == _QUEUE_ORDER, (
                "consulta sin índice"
            )
        prefix = self._path + "/"
        rows = sorted(
            (path, data)
            for path, data in self._db.docs.items()
            if path.startswith(prefix) and "/" not in path[len(prefix) :]
        )
        for field, op, value in self._filters:
            assert op == "==", "operador no admitido"
            rows = [(p, d) for p, d in rows if field in d and d[field] == value]
        # Orden estable: se aplica del campo menos significativo al más significativo y el
        # desempate final es el nombre del documento.
        for field, direction in reversed(self._orders):
            rows.sort(key=lambda row, f=field: row[1][f], reverse=direction == "DESCENDING")
        for path, data in rows[: self._limit]:
            if transaction is not None:
                transaction.remember(path)
            yield self._snapshot(ReviewRef(self._db, path), copy.deepcopy(data))


class ReviewFirestore(FakeFirestore):
    def collection(self, name: str) -> ReviewCollection:
        return ReviewCollection(self, name)

    def transactional(self, fn: Callable[[Any], Any]) -> Callable[[FakeTransaction], Any]:
        """Sustituye a `firestore_transactional`."""
        return lambda tx: self.run(fn, tx)


def install(monkeypatch: Any, module: Any) -> ReviewFirestore:
    """Conecta el adaptador de revisión de `module` con un Firestore falso nuevo."""
    fake = ReviewFirestore()
    monkeypatch.setattr(module, "firestore_client", lambda project, database: fake)
    monkeypatch.setattr(module, "firestore_transactional", fake.transactional)
    return fake
