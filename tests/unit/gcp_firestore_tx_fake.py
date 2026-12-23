"""Nombre propio para las pruebas de bloqueos.

El doble común ya borra dentro de la transacción y detecta los conflictos de lectura.
"""

from __future__ import annotations

from gcp_firestore_fake import FakeFirestore


class TransactionalFirestore(FakeFirestore):
    pass
