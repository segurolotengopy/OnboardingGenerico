"""Extiende el doble compartido de Firestore con lo que necesita la cola de revisión.

Agrega consultas ordenadas por varios campos (también dentro de una transacción) y la
detección de conflictos: si un documento leído cambió antes de confirmar, la transacción se
reejecuta, como hace el servicio. También rechaza una consulta sin índice declarado.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from typing import Any

from gcp_firestore_fake import (
    Aborted,
    AlreadyExists,
    Collection,
    FakeFirestore,
    FakeTransaction,
    Ref,
    Snapshot,
)

#: Tope de intentos por defecto del SDK.
_MAX_ATTEMPTS = 5

#: El índice `reviews_queue` de Terraform, después del filtro `state ==`.
_QUEUE_ORDER = [("priority", "DESCENDING"), ("created_at", "ASCENDING")]


class ReviewRef(Ref):
    def get(self, transaction: FakeTransaction | None = None) -> Snapshot:
        snapshot = super().get(transaction)
        if isinstance(transaction, ReviewTransaction):
            transaction.remember(self.path)
        return snapshot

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
            if isinstance(transaction, ReviewTransaction):
                transaction.remember(path)
            yield Snapshot(ReviewRef(self._db, path), copy.deepcopy(data))


class ReviewTransaction(FakeTransaction):
    def __init__(self, db: FakeFirestore) -> None:
        super().__init__(db)
        self.reads: dict[str, dict[str, Any] | None] = {}

    def remember(self, path: str) -> None:
        self.reads.setdefault(path, copy.deepcopy(self._db.docs.get(path)))

    def stale(self) -> bool:
        return any(self._db.docs.get(path) != data for path, data in self.reads.items())


class ReviewFirestore(FakeFirestore):
    def collection(self, name: str) -> ReviewCollection:
        return ReviewCollection(self, name)

    def transaction(self) -> ReviewTransaction:
        return ReviewTransaction(self)

    def transactional(self, fn: Callable[[Any], Any]) -> Callable[[ReviewTransaction], Any]:
        """Sustituye a `firestore_transactional`: reintenta y aplica las escrituras al final."""

        def _wrapped(tx: ReviewTransaction) -> Any:
            for _ in range(_MAX_ATTEMPTS):
                self.runs += 1
                tx.writes, tx.created, tx.reads = [], set(), {}
                result = fn(tx)
                if self.always_abort or self.abort_times > 0:
                    self.abort_times = max(0, self.abort_times - 1)
                    continue
                if self.before_commit is not None:
                    hook, self.before_commit = self.before_commit, None
                    hook()  # otro escritor confirma justo antes que esta transacción
                if tx.stale():
                    continue
                if any(path in self.docs for path in tx.created):
                    raise AlreadyExists("create sobre un documento existente")
                for ref, data in tx.writes:
                    self.docs[ref.path] = copy.deepcopy(data)
                return result
            raise ValueError("se agotaron los intentos") from Aborted()

        return _wrapped


def install(monkeypatch: Any, module: Any) -> ReviewFirestore:
    """Conecta el adaptador de revisión de `module` con un Firestore falso nuevo."""
    fake = ReviewFirestore()
    monkeypatch.setattr(module, "firestore_client", lambda project, database: fake)
    monkeypatch.setattr(module, "firestore_transactional", fake.transactional)
    return fake
