"""Recorrido acotado de los listados por estado, que continúa entre corridas.

Cada recorrido lee como máximo un número fijo de sesiones y guarda dónde quedó. La corrida
siguiente continúa desde ahí y, al llegar al final, vuelve al principio: toda sesión se
alcanza en un número finito de corridas, aunque haya muchas que no se pueden procesar.

El cursor queda en el almacén de idempotencia, sin caducidad, con la fecha de creación y el
identificador de una sesión, sin datos del titular. Perderlo o alterarlo solo cambia por
dónde empieza la corrida siguiente.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from ..domain.enums import SessionState
from ..domain.session import OnboardingSession
from ..domain.value_objects import SessionId, TenantId
from ..errors import ValidationError
from ..observability import get_logger
from ..ports.repository import SessionPosition

if TYPE_CHECKING:  # pragma: no cover
    from ..container import Container

_logger = get_logger("application.session_scan")

#: Sesiones que se piden al repositorio de una vez.
SCAN_PAGE: Final[int] = 200

#: Ámbito del almacén de idempotencia donde quedan los cursores.
CURSOR_SCOPE: Final[str] = "scan-cursor"


class SessionScan:
    """Recorre por estado las sesiones de un comercio, con un cursor por nombre y estado.

    El cursor avanza solo después de que quien consume procesó la página, así que un corte
    repite como máximo una página. Por eso quien consume debe agotar el iterador y limitar lo
    que toma con `take_limit`, no con `break`.
    """

    __slots__ = (
        "_c",
        "_name",
        "_save",
        "_stored",
        "_tenant_id",
        "read",
        "reads_capped",
        "takes_capped",
    )

    def __init__(
        self, container: Container, tenant_id: TenantId, name: str, *, save: bool = True
    ) -> None:
        self._c = container
        self._tenant_id = tenant_id
        self._name = name
        self._save = save
        #: Estados con una posición guardada.
        self._stored: set[SessionState] = set()
        #: Sesiones leídas por el último `walk`.
        self.read = 0
        #: Algún `walk` llegó a su tope de lectura o de entregas.
        self.reads_capped = False
        self.takes_capped = False

    def walk(
        self,
        state: SessionState,
        *,
        read_limit: int,
        take_limit: int | None = None,
        older_than: datetime | None = None,
        keep: Callable[[OnboardingSession], bool] | None = None,
    ) -> Iterator[OnboardingSession]:
        """Entrega las sesiones que cumplen `keep`, desde donde quedó la corrida anterior."""
        start = self._load(state)
        position, wrapped, taken = start, start is None, 0
        self.read = 0
        while True:
            size = min(SCAN_PAGE, read_limit - self.read)
            if size <= 0:
                self.reads_capped = True
                self._store(state, position)
                return
            page = self._c.sessions.list_by_state(
                self._tenant_id, state, limit=size, older_than=older_than, after=position
            )
            for session in page:
                current = SessionPosition(session.created_at, session.session_id)
                if wrapped and start is not None and current.order_key > start.order_key:
                    self._store(state, None)
                    return
                self.read += 1
                position = current
                if keep is not None and not keep(session):
                    continue
                yield session
                taken += 1
                if take_limit is not None and taken >= take_limit:
                    self.takes_capped = True
                    self._store(state, position)
                    return
            if len(page) < size:
                if wrapped:
                    self._store(state, None)
                    return
                wrapped, position = True, None
                continue
            self._store(state, position)

    def _key(self, state: SessionState) -> str:
        return f"{self._name}-{state}"

    def _load(self, state: SessionState) -> SessionPosition | None:
        """La posición guardada; `None` si no hay o no se entiende."""
        record = self._c.idempotency.result_for(self._tenant_id, CURSOR_SCOPE, self._key(state))
        if record is None:
            return None
        try:
            after: Any = record["after"]
            if after is None:
                return None
            self._stored.add(state)
            return SessionPosition(
                datetime.fromisoformat(after["created_at"]), SessionId(after["session_id"])
            )
        except (KeyError, TypeError, ValueError, ValidationError):
            self._stored.add(state)
            _logger.warning("cursor de recorrido ilegible: se empieza de nuevo")
            return None

    def _store(self, state: SessionState, position: SessionPosition | None) -> None:
        # Sin cursor guardado no hace falta escribir que se empieza desde el principio.
        if not self._save or (position is None and state not in self._stored):
            return
        after = (
            None
            if position is None
            else {
                "created_at": position.created_at.isoformat(),
                "session_id": position.session_id.value,
            }
        )
        self._c.idempotency.record_result(
            self._tenant_id, CURSOR_SCOPE, self._key(state), {"after": after}
        )
        if position is None:
            self._stored.discard(state)
        else:
            self._stored.add(state)


__all__ = ["CURSOR_SCOPE", "SCAN_PAGE", "SessionScan"]
