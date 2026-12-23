"""Dobles de Cloud KMS y de transacciones de Firestore para las claves de campo.

No deben ser más permisivos que el servicio: KMS exige el mismo nombre y dato autenticado, no
descifra con versiones destruidas ni destruye dos veces; la transacción se reejecuta si otro
escritor cambió datos antes de confirmar (más estricto que Firestore, que solo mira lo leído).
"""

from __future__ import annotations

import copy
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

from gcp_firestore_fake import Aborted, AlreadyExists, FakeFirestore, FakeTransaction

RING = "projects/p/locations/us-central1/keyRings/og-dev-keyring"


class InvalidArgument(Exception):  # noqa: N818 - imita el nombre de google.api_core
    pass


class FailedPrecondition(Exception):  # noqa: N818
    pass


class NotFound(Exception):  # noqa: N818
    pass


class State(IntEnum):
    ENABLED = 1
    DISABLED = 2
    DESTROYED = 3
    DESTROY_SCHEDULED = 4
    PENDING_GENERATION = 5


@dataclass
class Version:
    name: str
    state: Any


@dataclass
class Response:
    plaintext: bytes = b""
    ciphertext: bytes = b""


class FakeKms:
    def __init__(self, *tenants: str) -> None:
        self.versions: dict[str, list[Version]] = {}
        for tenant in tenants:
            self.add_key(f"{RING}/cryptoKeys/tenant-{tenant}")
        self.blobs: dict[bytes, tuple[str, bytes, bytes]] = {}
        self.calls: list[str] = []
        self.destroyed: list[str] = []
        self.raw_states = False  # la respuesta trae el número, no el enumerado

    def add_key(self, key: str) -> None:
        self.versions[key] = [Version(f"{key}/cryptoKeyVersions/1", State.ENABLED)]

    def _usable(self, key: str) -> None:
        if key not in self.versions:
            raise NotFound(key)
        if not any(v.state == State.ENABLED for v in self.versions[key]):
            raise FailedPrecondition("sin versión habilitada")

    def encrypt(self, request: dict[str, Any]) -> Response:
        self.calls.append("encrypt")
        self._usable(request["name"])
        blob = secrets.token_bytes(48)
        self.blobs[blob] = (
            request["name"],
            request["plaintext"],
            request["additional_authenticated_data"],
        )
        return Response(ciphertext=blob)

    def decrypt(self, request: dict[str, Any]) -> Response:
        self.calls.append("decrypt")
        self._usable(request["name"])
        stored = self.blobs.get(request["ciphertext"])
        aad = request["additional_authenticated_data"]
        if stored is None or stored[0] != request["name"] or stored[2] != aad:
            raise InvalidArgument("descifrado fallido")
        return Response(plaintext=stored[1])

    def _find(self, name: str) -> Version:
        for versions in self.versions.values():
            for version in versions:
                if version.name == name:
                    return version
        raise NotFound(name)

    def _view(self, version: Version) -> Version:
        state = int(version.state) if self.raw_states else version.state
        return Version(version.name, state)

    def list_crypto_key_versions(self, request: dict[str, Any]) -> list[Version]:
        if request["parent"] not in self.versions:
            raise NotFound(request["parent"])
        return [self._view(v) for v in self.versions[request["parent"]]]

    def get_crypto_key_version(self, request: dict[str, Any]) -> Version:
        return self._view(self._find(request["name"]))

    def destroy_crypto_key_version(self, request: dict[str, Any]) -> None:
        version = self._find(request["name"])
        if version.state not in (State.ENABLED, State.DISABLED):
            raise FailedPrecondition("la versión no admite destrucción")
        version.state = State.DESTROY_SCHEDULED
        self.destroyed.append(version.name)


class ContendedFirestore(FakeFirestore):
    def __init__(self) -> None:
        super().__init__()
        #: Se ejecuta una vez, entre las lecturas y la confirmación de una transacción.
        self.interleave: Callable[[], Any] | None = None

    def run(self, fn: Callable[[Any], None], tx: FakeTransaction) -> None:
        for _ in range(5):
            self.runs += 1
            tx.writes = []
            tx.created = set()
            seen = copy.deepcopy(self.docs)
            fn(tx)
            if self.interleave is not None:
                hook, self.interleave = self.interleave, None
                hook()
            if self.always_abort or (tx.writes and self.docs != seen):
                continue
            if any(path in self.docs for path in tx.created):
                raise AlreadyExists("create sobre un documento existente")
            for ref, data in tx.writes:
                self.docs[ref.path] = copy.deepcopy(data)
            return
        error = ValueError("exceeded 5 attempts")
        error.__cause__ = Aborted()
        raise error
