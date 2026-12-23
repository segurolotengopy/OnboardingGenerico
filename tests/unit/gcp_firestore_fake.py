"""Doble de Firestore hecho a mano (sin el SDK), compartido por las pruebas de Google.

No debe ser más permisivo que el servicio: rechaza lecturas después de una escritura y
`create` sobre un documento que ya existe.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from typing import Any


class AlreadyExists(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


class Aborted(Exception):  # noqa: N818
    pass


class NotFound(Exception):  # noqa: N818
    pass


# ----------------------------------------------------------------------------
# Firestore falso
# ----------------------------------------------------------------------------


class Snapshot:
    def __init__(self, ref: Ref, data: dict[str, Any] | None) -> None:
        self.id = ref.id
        self.exists = data is not None
        self._data = data

    def to_dict(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._data)


class Ref:
    def __init__(self, db: FakeFirestore, path: str) -> None:
        self._db = db
        self.path = path
        self.id = path.rsplit("/", 1)[-1]

    def collection(self, name: str) -> Collection:
        return Collection(self._db, f"{self.path}/{name}")

    def get(self, transaction: FakeTransaction | None = None) -> Snapshot:
        if transaction is not None:
            transaction.note_read()
        return Snapshot(self, self._db.docs.get(self.path))

    def create(self, data: dict[str, Any]) -> None:
        if self.path in self._db.docs:
            raise AlreadyExists(self.path)
        self._db.docs[self.path] = copy.deepcopy(data)

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        previous = self._db.docs.get(self.path, {}) if merge else {}
        self._db.docs[self.path] = {**previous, **copy.deepcopy(data)}

    def delete(self) -> None:
        self._db.docs.pop(self.path, None)


class Query:
    def __init__(self, db: FakeFirestore, collection: str) -> None:
        self._db = db
        self._collection = collection
        self._filters: list[tuple[str, str, Any]] = []
        self._order: str | None = None
        self._limit: int | None = None

    def where(self, field: str, op: str, value: Any) -> Query:
        self._filters.append((field, op, value))
        return self

    def order_by(self, field: str) -> Query:
        self._order = field
        return self

    def select(self, fields: list[str]) -> Query:
        return self

    def limit(self, n: int) -> Query:
        self._limit = n
        return self

    def stream(self) -> Iterator[Snapshot]:
        prefix = self._collection + "/"
        rows = [
            (path, data)
            for path, data in self._db.docs.items()
            if path.startswith(prefix) and "/" not in path[len(prefix) :]
        ]
        for field, op, value in self._filters:
            rows = [
                (p, d) for p, d in rows if (d[field] == value if op == "==" else d[field] < value)
            ]
        order = self._order
        if order is not None:
            rows.sort(key=lambda row: row[1][order])
        if self._limit is not None:
            rows = rows[: self._limit]
        for path, data in rows:
            yield Snapshot(Ref(self._db, path), data)


class Collection(Query):
    def __init__(self, db: FakeFirestore, path: str) -> None:
        super().__init__(db, path)
        self._path = path

    def document(self, doc_id: str) -> Ref:
        return Ref(self._db, f"{self._path}/{doc_id}")


class FakeTransaction:
    def __init__(self, db: FakeFirestore) -> None:
        self._db = db
        self.writes: list[tuple[Ref, dict[str, Any]]] = []
        self.created: set[str] = set()

    def note_read(self) -> None:
        # Regla de Firestore: todas las lecturas van antes de cualquier escritura.
        assert not self.writes, "lectura después de una escritura en la transacción"

    def set(self, ref: Ref, data: dict[str, Any], **kwargs: Any) -> None:
        assert not kwargs, "no se admite merge"
        self.writes.append((ref, data))

    def create(self, ref: Ref, data: dict[str, Any]) -> None:
        self.created.add(ref.path)
        self.writes.append((ref, data))


class FakeFirestore:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.runs = 0
        self.abort_times = 0
        self.always_abort = False
        self.before_commit: Callable[[], None] | None = None

    def collection(self, name: str) -> Collection:
        return Collection(self, name)

    def transaction(self) -> FakeTransaction:
        return FakeTransaction(self)

    def run(self, fn: Callable[[Any], None], tx: FakeTransaction) -> None:
        """Imita `firestore.transactional`: reejecuta ante Aborted y aplica al final."""
        attempts = 0
        while True:
            attempts += 1
            self.runs += 1
            tx.writes = []
            tx.created = set()
            fn(tx)
            if self.always_abort and attempts >= 3:
                error = ValueError("exceeded 3 attempts")
                error.__cause__ = Aborted()
                raise error
            if self.abort_times > 0 or self.always_abort:
                self.abort_times = max(0, self.abort_times - 1)
                continue
            if self.before_commit is not None:
                hook, self.before_commit = self.before_commit, None
                hook()  # otro escritor confirma justo antes que esta transacción
            if any(path in self.docs for path in tx.created):
                raise AlreadyExists("create sobre un documento existente")  # al confirmar
            for ref, data in tx.writes:
                self.docs[ref.path] = copy.deepcopy(data)
            return
