"""Doble de Firestore hecho a mano (sin el SDK), compartido por las pruebas de Google.

No debe ser más permisivo que el servicio: rechaza lecturas después de una escritura y
`create` sobre un documento que ya existe. Solo las lecturas hechas **dentro** de una
transacción participan de su detección de conflictos: si uno de esos documentos cambió antes de
confirmar, la transacción se reejecuta.
"""

from __future__ import annotations

import copy
import operator
from collections.abc import Callable, Iterator
from typing import Any

#: Tope de intentos por defecto del SDK.
_MAX_ATTEMPTS = 5

_OPERATORS: dict[str, Callable[[Any, Any], Any]] = {
    "==": operator.eq,
    "<": operator.lt,
    "<=": operator.le,
}


class AlreadyExists(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


class Aborted(Exception):  # noqa: N818
    pass


class NotFound(Exception):  # noqa: N818
    pass


# ----------------------------------------------------------------------------
# Firestore falso
# ----------------------------------------------------------------------------


#: Límites del servicio que el doble aplica al escribir.
_MAX_DOCUMENT_BYTES = 1_048_576
_MAX_DEPTH = 20


class InvalidArgument(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


class PermissionDenied(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


def _size(value: Any, depth: int) -> int:
    """Tamaño aproximado de un valor; rechaza las formas que Firestore no admite."""
    if depth > _MAX_DEPTH:
        raise InvalidArgument("demasiados niveles de anidamiento")
    if isinstance(value, dict):
        total = 0
        for name, inner in value.items():
            if not name or (name.startswith("__") and name.endswith("__")):
                raise InvalidArgument(f"nombre de campo no admitido: {name!r}")
            total += len(name.encode()) + 1 + _size(inner, depth + 1)
        return total
    if isinstance(value, list):
        if any(isinstance(inner, list) for inner in value):
            raise InvalidArgument("arreglos anidados")
        return sum(_size(inner, depth + 1) for inner in value)
    if isinstance(value, str):
        return len(value.encode()) + 1
    return 8


def check_document(data: dict[str, Any]) -> None:
    if _size(data, 0) > _MAX_DOCUMENT_BYTES:
        raise InvalidArgument("el documento supera el tamaño máximo")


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
            transaction.remember(self.path)
        return Snapshot(self, self._db.docs.get(self.path))

    def create(self, data: dict[str, Any]) -> None:
        self._db.require_writable()
        check_document(data)
        if self.path in self._db.docs:
            raise AlreadyExists(self.path)
        self._db.docs[self.path] = copy.deepcopy(data)

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        self._db.require_writable()
        previous = self._db.docs.get(self.path, {}) if merge else {}
        check_document({**previous, **data})
        self._db.docs[self.path] = {**previous, **copy.deepcopy(data)}

    def update(self, data: dict[str, Any]) -> None:
        self._db.require_writable()
        if self.path not in self._db.docs:
            raise NotFound(self.path)
        self.set(data, merge=True)

    def delete(self) -> None:
        self._db.require_writable()
        self._db.docs.pop(self.path, None)


class Query:
    def __init__(self, db: FakeFirestore, collection: str) -> None:
        self._db = db
        self._collection = collection
        self._filters: list[tuple[str, str, Any]] = []
        self._orders: list[str] = []
        self._after: dict[str, Any] | None = None
        self._fields: list[str] | None = None
        self._limit: int | None = None

    def where(self, field: str, op: str, value: Any) -> Query:
        self._filters.append((field, op, value))
        return self

    def order_by(self, field: str) -> Query:
        self._orders.append(field)
        return self

    def start_after(self, cursor: dict[str, Any]) -> Query:
        # Como el SDK: el cursor nombra exactamente los campos ordenados.
        if set(cursor) != set(self._orders):
            raise InvalidArgument("el cursor no coincide con el orden pedido")
        self._after = dict(cursor)
        return self

    def select(self, fields: list[str]) -> Query:
        self._fields = list(fields)
        return self

    def limit(self, n: int) -> Query:
        self._limit = n
        return self

    def _position(self, path: str, data: dict[str, Any]) -> tuple[Any, ...]:
        """Valores de la fila en el orden pedido; `__name__` es la ruta del documento."""
        return tuple(path if field == "__name__" else data[field] for field in self._orders)

    def _snapshot(self, ref: Ref, data: dict[str, Any]) -> Snapshot:
        """Con `select`, solo los campos pedidos; `select([])` no trae ninguno."""
        if self._fields is not None:
            data = {name: data[name] for name in self._fields if name in data}
        return Snapshot(ref, data)

    def stream(self, transaction: FakeTransaction | None = None) -> Iterator[Snapshot]:
        if transaction is not None:
            transaction.note_read()
        prefix = self._collection + "/"
        rows = [
            (path, data)
            for path, data in self._db.docs.items()
            if path.startswith(prefix) and "/" not in path[len(prefix) :]
        ]
        # Como el servicio: un documento sin el campo filtrado u ordenado no sale en la consulta.
        for field, op, value in self._filters:
            compare = _OPERATORS[op]
            rows = [(p, d) for p, d in rows if field in d and compare(d[field], value)]
        rows = [(p, d) for p, d in rows if all(f in d for f in self._orders if f != "__name__")]
        # Firestore devuelve por identificador de documento, que además desempata el orden pedido.
        rows.sort(key=lambda row: row[0])
        if self._orders:
            rows.sort(key=lambda row: self._position(*row))
        if self._after is not None:
            start = tuple(
                value.path if field == "__name__" else value
                for field, value in ((f, self._after[f]) for f in self._orders)
            )
            rows = [row for row in rows if self._position(*row) > start]
        if self._limit is not None:
            rows = rows[: self._limit]
        for path, data in rows:
            if transaction is not None:
                transaction.remember(path)
            yield self._snapshot(Ref(self._db, path), data)


class Collection(Query):
    def __init__(self, db: FakeFirestore, path: str) -> None:
        super().__init__(db, path)
        self._path = path

    def document(self, doc_id: str) -> Ref:
        return Ref(self._db, f"{self._path}/{doc_id}")


class FakeTransaction:
    def __init__(self, db: FakeFirestore) -> None:
        self._db = db
        #: La base que abrió la transacción y que la confirma.
        self.database = db
        self.writes: list[tuple[Ref, dict[str, Any]]] = []
        self.created: set[str] = set()
        self.deletes: set[str] = set()
        self.reads: dict[str, dict[str, Any] | None] = {}

    def reset(self) -> None:
        self.writes, self.created, self.deletes, self.reads = [], set(), set(), {}

    def remember(self, path: str) -> None:
        self.reads.setdefault(path, copy.deepcopy(self._db.docs.get(path)))

    def stale(self) -> bool:
        return any(self._db.docs.get(path) != data for path, data in self.reads.items())

    def note_read(self) -> None:
        # Regla de Firestore: todas las lecturas van antes de cualquier escritura.
        assert not self.writes, "lectura después de una escritura en la transacción"

    def set(self, ref: Ref, data: dict[str, Any], **kwargs: Any) -> None:
        assert not kwargs, "no se admite merge"
        self._db.require_own(ref)
        self.writes.append((ref, data))

    def create(self, ref: Ref, data: dict[str, Any]) -> None:
        self._db.require_own(ref)
        self.created.add(ref.path)
        self.writes.append((ref, data))

    def delete(self, ref: Ref) -> None:
        self._db.require_own(ref)
        self.deletes.add(ref.path)
        self.writes.append((ref, {}))


class FakeBatch:
    """Lote de escrituras: se aplican al confirmar, solo sobre su propia base."""

    def __init__(self, db: FakeFirestore) -> None:
        self._db = db
        self._writes: list[Callable[[], None]] = []

    def _add(self, ref: Ref, write: Callable[[], None]) -> None:
        self._db.require_writable()
        self._db.require_own(ref)
        self._writes.append(write)

    def set(self, ref: Ref, data: dict[str, Any], merge: bool = False) -> None:
        self._add(ref, lambda: ref.set(data, merge=merge))

    def update(self, ref: Ref, data: dict[str, Any]) -> None:
        self._add(ref, lambda: ref.update(data))

    def delete(self, ref: Ref) -> None:
        self._add(ref, ref.delete)

    def commit(self) -> None:
        self._db.require_writable()
        for write in self._writes:
            write()


class FakeFirestore:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.runs = 0
        self.abort_times = 0
        self.always_abort = False
        self.before_commit: Callable[[], None] | None = None
        #: Imita una identidad con solo lectura sobre esta base (IAM): toda escritura falla.
        self.read_only = False

    def require_writable(self) -> None:
        if self.read_only:
            raise PermissionDenied("la identidad solo puede leer esta base")

    def require_own(self, ref: Ref) -> None:
        """El servicio no admite en una operación referencias de otra base."""
        if ref._db is not self:
            raise InvalidArgument("la referencia es de otra base")

    def batch(self) -> FakeBatch:
        return FakeBatch(self)

    def collection(self, name: str) -> Collection:
        return Collection(self, name)

    def transaction(self) -> FakeTransaction:
        return FakeTransaction(self)

    def run(self, fn: Callable[[Any], Any], tx: FakeTransaction) -> Any:
        """Imita `firestore.transactional`: reejecuta ante conflicto y aplica al final."""
        self.require_writable()
        for _ in range(_MAX_ATTEMPTS):
            self.runs += 1
            tx.reset()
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
                raise AlreadyExists("create sobre un documento existente")  # al confirmar
            for ref, data in tx.writes:
                if ref.path not in tx.deletes:
                    check_document(data)  # el servicio rechaza la transacción entera
            for ref, data in tx.writes:
                if ref.path in tx.deletes:
                    self.docs.pop(ref.path, None)
                else:
                    self.docs[ref.path] = copy.deepcopy(data)
            return result
        raise ValueError("se agotaron los intentos") from Aborted()
