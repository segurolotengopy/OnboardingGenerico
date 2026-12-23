"""Adaptadores de GCP: Firestore, GCS, Tink y Secret Manager.

La diferencia estructural con AWS, que no es cosmética:

**No existe `dynamodb:LeadingKeys` ni nada equivalente.** IAM Conditions no
expone atributos de clave de fila o documento, y las Security Rules de
Firestore son irrelevantes para un backend porque *"the server client
libraries bypass all Firestore Security Rules"*. La brecha es peligrosa
porque es **silenciosa**: el código funciona, simplemente no está aislado.

Consecuencias asumidas aquí:

1. El alcance por tenant se aplica **explícitamente** en cada operación, con
   la colección raíz por tenant (``tenants/{tenant_id}/sessions/{id}``).
2. El cifrado de sobre con `tenant_id` como AAD es lo que convierte un bug de
   alcance en un fallo de descifrado. **Es requisito, no defensa en
   profundidad opcional.**
3. Se complementa fuera del código con: base de datos Firestore por tenant
   (tope 100) o proyecto por tenant para clientes de alto valor, WIF con
   `attribute.tenant`, VPC Service Controls como perímetro y Data Access audit
   logs con alertas de desalineación tenant/token.

Además, **single-table no se emula bien en Firestore**: no hay consultas de
rango sobre clave de ordenación. Si el modelo fuera agresivamente
single-table, el destino correcto sería Bigtable (row keys ordenadas) o
Spanner (el único con change streams reales: orden garantizado y replay de
7 días).
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final

from ...config import Settings
from ...crypto.envelope import escape_component
from ...domain.enums import ArtifactSlot, Capability, SessionState
from ...domain.events import AuditEvent
from ...domain.session import OnboardingSession
from ...domain.value_objects import ObjectRef, ProviderRef, SessionId, TenantId, utc_now
from ...errors import (
    AuditSequenceConflictError,
    ConcurrencyError,
    ConfigurationError,
    DecryptionError,
    LockAcquisitionError,
    OnboardingError,
    TenantIsolationError,
    ValidationError,
)
from ...ports.crypto import FieldCipher, KeyProvider
from ...ports.object_storage import ObjectStorage, PresignedUpload
from ...ports.provisioning import PublishedSpec
from ...ports.repository import (
    CLAIMS_SCOPE,
    CapabilityRegistryRepository,
    FlowSpecRepository,
    IdempotencyStore,
    MutexLock,
    SessionRepository,
)
from ...ports.secrets import SecretsProvider
from ..session_codec import (
    audit_event_from_document,
    audit_event_to_document,
    session_from_document,
    session_to_document,
)
from ._client import (
    firestore_client,
    firestore_transactional,
    kms_client,
    secret_manager_client,
    signing_access_token,
    storage_client,
)


def _sequence_conflict(session_id: str, sequence: int | None = None) -> AuditSequenceConflictError:
    """Error de dominio para una secuencia de auditoría ya ocupada."""
    return AuditSequenceConflictError(
        "ese número de secuencia ya está ocupado en la cadena de auditoría",
        session_id=session_id,
        sequence=sequence,
    )


def _has_class_name(exc: BaseException | None, name: str) -> bool:
    """Indica si `exc` (o su causa encadenada) es de una clase con ese nombre.

    Se compara por nombre para no importar `google.api_core` a nivel de módulo. No se recorre
    `__context__`: es el error que se estaba manejando, no la causa de este.
    """
    seen = 0
    while exc is not None and seen < 5:
        if any(cls.__name__ == name for cls in type(exc).__mro__):
            return True
        exc = exc.__cause__
        seen += 1
    return False


def _firestore(settings: Settings) -> Any:
    """Cliente de la base de datos de Firestore configurada."""
    return firestore_client(settings.gcp_project, settings.firestore_database)


def _tenant_root(db: Any, tenant_id: TenantId) -> Any:
    """Documento raíz del tenant. **Todo** acceso pasa por aquí."""
    return db.collection("tenants").document(tenant_id.value)


class FirestoreSessionRepository(SessionRepository):
    """Sesiones en `tenants/{tenant}/sessions/{session}`.

    El bloqueo optimista se hace con una **transacción** que lee `version` y
    escribe solo si no cambió; Firestore no tiene `ConditionExpression`.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _db(self) -> Any:
        return _firestore(self._settings)

    def get(self, tenant_id: TenantId, session_id: SessionId) -> OnboardingSession:
        session = self.find(tenant_id, session_id)
        if session is None:
            from ...errors import SessionNotFoundError

            raise SessionNotFoundError(
                "la sesión no existe dentro del alcance del tenant",
                tenant_id=tenant_id.value,
                session_id=session_id.value,
            )
        return session

    def _decode(self, tenant_id: TenantId, snapshot: Any) -> OnboardingSession:
        data = snapshot.to_dict() or {}
        aggregate = data.get("aggregate")
        if not isinstance(aggregate, Mapping):
            raise ValidationError("el documento de sesión no tiene agregado", field="aggregate")
        return session_from_document(aggregate, tenant_id=tenant_id)

    def find(self, tenant_id: TenantId, session_id: SessionId) -> OnboardingSession | None:
        snapshot = (
            _tenant_root(self._db(), tenant_id)
            .collection("sessions")
            .document(session_id.value)
            .get()
        )
        if not snapshot.exists:
            return None
        return self._decode(tenant_id, snapshot)

    def save(
        self, session: OnboardingSession, *, expected_version: int | None = None
    ) -> OnboardingSession:
        return self._write(session, (), expected_version, None)

    def save_with_audit(
        self,
        session: OnboardingSession,
        events: Sequence[AuditEvent],
        *,
        expected_version: int | None = None,
        session_data: Mapping[str, Any] | None = None,
    ) -> OnboardingSession:
        """Guarda la sesión, sus eventos y sus datos en una sola transacción (todo o nada)."""
        return self._write(session, tuple(events), expected_version, session_data)

    def _write(
        self,
        session: OnboardingSession,
        events: Sequence[AuditEvent],
        expected_version: int | None,
        session_data: Mapping[str, Any] | None,
    ) -> OnboardingSession:
        db = self._db()
        root = _tenant_root(db, session.tenant_id)
        document = root.collection("sessions").document(session.session_id.value)
        audit = root.collection("audit")
        references = [
            (event, audit.document(f"{event.session_id}-{event.sequence:06d}")) for event in events
        ]
        for event, _ in references:
            if event.tenant_id != session.tenant_id.value:
                raise TenantIsolationError("el evento no pertenece al inquilino de la sesión")
            if event.session_id != session.session_id.value:
                raise ValidationError("el evento pertenece a otra sesión", field="events")
        # Campos de consulta en la raíz (con índice); el agregado completo va
        # codificado en `aggregate`. `created_at` es una fecha nativa para
        # poder ordenar y comparar en las consultas.
        payload = {
            "state": str(session.state),
            "created_at": session.created_at,
            "external_ref": session.external_ref,
            "version": session.version,
            "aggregate": session_to_document(session),
        }

        def _run(tx: Any) -> None:
            # Todas las lecturas antes de cualquier escritura y sin efectos
            # externos: el SDK puede reejecutar esta función ante `Aborted`.
            if expected_version is not None:
                snapshot = document.get(transaction=tx)
                actual = int((snapshot.to_dict() or {}).get("version", 0)) if snapshot.exists else 0
                if actual != expected_version:
                    raise ConcurrencyError(
                        "otro escritor avanzó la versión de la sesión",
                        expected_version=expected_version,
                        actual_version=actual,
                    )
            for event, reference in references:
                if reference.get(transaction=tx).exists:
                    raise _sequence_conflict(event.session_id, event.sequence)
            tx.set(document, payload)
            if session_data is not None:
                claims = f"{CLAIMS_SCOPE}--{session.session_id.value}"
                tx.set(
                    root.collection("idempotency").document(claims), {"result": dict(session_data)}
                )
            for event, reference in references:
                tx.create(reference, audit_event_to_document(event))

        try:
            firestore_transactional(_run)(db.transaction())
        except (ConcurrencyError, AuditSequenceConflictError):
            raise
        except Exception as exc:
            if _has_class_name(exc, "Aborted"):
                # Con contención persistente el SDK agota los reintentos y
                # lanza `ValueError` encadenado a `Aborted`.
                raise ConcurrencyError(
                    "otro escritor avanzó la versión de la sesión",
                    expected_version=expected_version,
                ) from exc
            if _has_class_name(exc, "AlreadyExists") and references:
                # Otro escritor ocupó una secuencia entre la lectura y la confirmación.
                raise _sequence_conflict(session.session_id.value) from exc
            raise
        return session

    def list_by_state(
        self,
        tenant_id: TenantId,
        state: SessionState,
        *,
        limit: int = 50,
        older_than: datetime | None = None,
    ) -> tuple[OnboardingSession, ...]:
        db = self._db()
        query = _tenant_root(db, tenant_id).collection("sessions").where("state", "==", str(state))
        if older_than is not None:
            query = query.where("created_at", "<", older_than)
        query = query.order_by("created_at").limit(limit)
        return tuple(self._decode(tenant_id, document) for document in query.stream())

    def find_by_external_ref(
        self, tenant_id: TenantId, external_ref: str
    ) -> OnboardingSession | None:
        db = self._db()
        results = list(
            _tenant_root(db, tenant_id)
            .collection("sessions")
            .where("external_ref", "==", external_ref)
            .limit(1)
            .stream()
        )
        if not results:
            return None
        return self._decode(tenant_id, results[0])

    def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append-only con `create()`: falla si el documento ya existe."""
        db = self._db()
        reference = (
            _tenant_root(db, TenantId(event.tenant_id))
            .collection("audit")
            .document(f"{event.session_id}-{event.sequence:06d}")
        )
        try:
            reference.create(audit_event_to_document(event))
        except Exception as exc:
            if _has_class_name(exc, "AlreadyExists"):
                raise AuditSequenceConflictError(
                    "ese número de secuencia ya está ocupado en la cadena de auditoría",
                    session_id=event.session_id,
                    sequence=event.sequence,
                ) from exc
            raise
        return event

    def audit_trail(self, tenant_id: TenantId, session_id: SessionId) -> tuple[AuditEvent, ...]:
        db = self._db()
        documents = (
            _tenant_root(db, tenant_id)
            .collection("audit")
            .where("session_id", "==", session_id.value)
            .order_by("sequence")
            .stream()
        )
        events = []
        for document in documents:
            data = document.to_dict() or {}
            if data.get("tenant_id") != tenant_id.value:
                raise TenantIsolationError("el evento no pertenece al inquilino solicitado")
            events.append(audit_event_from_document(data))
        events.sort(key=lambda e: e.sequence)
        return tuple(events)

    def list_session_ids(self, tenant_id: TenantId, *, limit: int = 1000) -> tuple[SessionId, ...]:
        db = self._db()
        documents = (
            _tenant_root(db, tenant_id).collection("sessions").select([]).limit(limit).stream()
        )
        return tuple(SessionId(document.id) for document in documents)


class FirestoreCapabilityRegistry(CapabilityRegistryRepository):
    """Catálogo en `catalog/{capability}/providers/{provider}` y vínculos por tenant."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _db(self) -> Any:
        return _firestore(self._settings)

    def register_provider(
        self,
        capability: Capability,
        provider: ProviderRef,
        *,
        countries: Sequence[str],
        document_types: Sequence[str],
        active: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        (
            self._db()
            .collection("catalog")
            .document(str(capability))
            .collection("providers")
            .document(provider.provider_id)
            .set(
                {
                    "version": provider.version,
                    "countries": list(countries),
                    "document_types": list(document_types),
                    "active": active,
                    "metadata": dict(metadata or {}),
                }
            )
        )

    def list_providers(
        self,
        capability: Capability,
        *,
        country: str | None = None,
        document_type: str | None = None,
        only_active: bool = True,
    ) -> tuple[ProviderRef, ...]:
        query = self._db().collection("catalog").document(str(capability)).collection("providers")
        if only_active:
            query = query.where("active", "==", True)
        results = []
        for document in query.stream():
            data = document.to_dict() or {}
            # La cobertura se filtra en memoria: `*` cubre todo, como en AWS.
            declared_countries = data.get("countries", [])
            if country and country not in declared_countries and "*" not in declared_countries:
                continue
            declared_types = data.get("document_types", [])
            if document_type and document_type not in declared_types and "*" not in declared_types:
                continue
            results.append(ProviderRef(document.id, str(data.get("version", "unknown"))))
        return tuple(results)

    def is_registered(self, capability: Capability, provider_id: str) -> bool:
        # `.exists` llega sin tipar desde el SDK de Firestore: se estrecha a
        # bool aquí para no propagar `Any` fuera del adaptador.
        snapshot = (
            self._db()
            .collection("catalog")
            .document(str(capability))
            .collection("providers")
            .document(provider_id)
            .get()
        )
        return bool(snapshot.exists)

    def is_active(self, capability: Capability, provider_id: str) -> bool:
        snapshot = (
            self._db()
            .collection("catalog")
            .document(str(capability))
            .collection("providers")
            .document(provider_id)
            .get()
        )
        return bool(snapshot.exists and (snapshot.to_dict() or {}).get("active", False))

    def bind_tenant(
        self,
        tenant_id: TenantId,
        capability: Capability,
        *,
        primary: str,
        fallbacks: Sequence[str] = (),
    ) -> None:
        db = self._db()
        _tenant_root(db, tenant_id).collection("capabilities").document(str(capability)).set(
            {"primary": primary, "fallbacks": list(fallbacks)}
        )

    def resolve_provider(
        self, tenant_id: TenantId, capability: Capability, *, country: str, document_type: str
    ) -> tuple[ProviderRef, ...]:
        db = self._db()
        snapshot = (
            _tenant_root(db, tenant_id).collection("capabilities").document(str(capability)).get()
        )
        if not snapshot.exists:
            return ()
        binding = snapshot.to_dict() or {}
        available = {
            p.provider_id: p
            for p in self.list_providers(capability, country=country, document_type=document_type)
        }
        chain = [binding.get("primary", ""), *binding.get("fallbacks", [])]
        return tuple(available[pid] for pid in chain if pid in available)

    def tenant_capabilities(self, tenant_id: TenantId) -> tuple[Capability, ...]:
        db = self._db()
        return tuple(
            Capability(document.id)
            for document in _tenant_root(db, tenant_id).collection("capabilities").stream()
        )


class FirestoreMutexLock(MutexLock):
    """Mutex con transacción y token de vallado.

    Firestore no tiene escritura condicional: tomar y liberar leen y escriben dentro de una
    misma transacción, así que de dos llamadas simultáneas solo una gana. El token es
    aleatorio y solo quien lo recibió puede liberar.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _document(self, db: Any, tenant_id: TenantId, resource: str) -> Any:
        return _tenant_root(db, tenant_id).collection("locks").document(resource)

    def acquire(self, tenant_id: TenantId, resource: str, *, ttl_seconds: int = 60) -> str:
        import time
        from uuid import uuid4

        db = _firestore(self._settings)
        document = self._document(db, tenant_id, resource)
        token = uuid4().hex

        def busy() -> LockAcquisitionError:
            return LockAcquisitionError(
                "el recurso está bloqueado por otro titular",
                tenant_id=tenant_id.value,
                resource=resource,
            )

        def _run(tx: Any) -> None:
            snapshot = document.get(transaction=tx)
            now = int(time.time())
            if snapshot.exists and int((snapshot.to_dict() or {}).get("expires_at", 0)) > now:
                raise busy()
            tx.set(document, {"fence_token": token, "expires_at": now + ttl_seconds})

        try:
            firestore_transactional(_run)(db.transaction())
        except LockAcquisitionError:
            raise
        except Exception as exc:
            if _has_class_name(exc, "Aborted"):
                raise busy() from exc  # contención: otro lo está tomando
            raise
        return token

    def release(self, tenant_id: TenantId, resource: str, token: str) -> bool:
        db = _firestore(self._settings)
        document = self._document(db, tenant_id, resource)

        def _run(tx: Any) -> bool:
            snapshot = document.get(transaction=tx)
            if not snapshot.exists or (snapshot.to_dict() or {}).get("fence_token") != token:
                return False
            tx.delete(document)
            return True

        try:
            return bool(firestore_transactional(_run)(db.transaction()))
        except Exception as exc:
            if _has_class_name(exc, "Aborted"):
                return False  # no se liberó: vence solo
            raise

    def is_held(self, tenant_id: TenantId, resource: str) -> bool:
        import time

        snapshot = self._document(_firestore(self._settings), tenant_id, resource).get()
        return bool(
            snapshot.exists
            and int((snapshot.to_dict() or {}).get("expires_at", 0)) > int(time.time())
        )


class FirestoreIdempotencyStore(IdempotencyStore):
    """Claves de idempotencia con **TTL policy** de Firestore.

    Es el único uso legítimo del TTL: los documentos de expediente nunca
    llevan campo de caducidad.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _document(self, tenant_id: TenantId, scope: str, key: str) -> Any:
        db = _firestore(self._settings)
        return _tenant_root(db, tenant_id).collection("idempotency").document(f"{scope}--{key}")

    def reserve(
        self, tenant_id: TenantId, scope: str, key: str, *, ttl_seconds: int = 86_400
    ) -> bool:
        from datetime import timedelta

        try:
            self._document(tenant_id, scope, key).create(
                {"expires_at": datetime.now(UTC) + timedelta(seconds=ttl_seconds)}
            )
        except Exception as exc:
            # Solo «ya existe» significa reservada; cualquier otro fallo se propaga.
            if not _has_class_name(exc, "AlreadyExists"):
                raise
            return False
        return True

    def result_for(self, tenant_id: TenantId, scope: str, key: str) -> Mapping[str, Any] | None:
        snapshot = self._document(tenant_id, scope, key).get()
        if not snapshot.exists:
            return None
        data = snapshot.to_dict() or {}
        result = data.get("result")
        return dict(result) if isinstance(result, dict) else None

    def record_result(
        self, tenant_id: TenantId, scope: str, key: str, result: Mapping[str, Any]
    ) -> None:
        self._document(tenant_id, scope, key).set({"result": dict(result)}, merge=True)


class FirestoreFlowSpecRepository(FlowSpecRepository):
    """Specs publicadas en Firestore, con los artefactos compilados en GCS."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def publish(self, document: Mapping[str, Any]) -> str:
        from ...composer.spec import FlowSpec

        spec = FlowSpec.parse(document)
        db = _firestore(self._settings)
        db.collection("flow_specs").document(f"{spec.key}--{spec.version}").create(
            {
                "key": spec.key,
                "version": spec.version,
                "content_hash": spec.content_hash,
                "document": dict(document),
                "state": "PUBLISHED",
            }
        )
        return spec.content_hash

    def get_version(self, key: str, version: str) -> Mapping[str, Any] | None:
        """El documento publicado; `IntegrityError` si no coincide con su hash."""
        from ...composer.spec import FlowSpec
        from ...errors import IntegrityError

        db = _firestore(self._settings)
        snapshot = db.collection("flow_specs").document(f"{key}--{version}").get()
        if not snapshot.exists:
            return None
        data = snapshot.to_dict() or {}
        document = data.get("document")
        if not isinstance(document, dict):
            return None
        if FlowSpec.parse(document).content_hash != data.get("content_hash"):
            raise IntegrityError("el contenido de la spec no coincide con el publicado", key=key)
        return dict(document)

    def published(self) -> Iterator[PublishedSpec]:
        """Specs publicadas; `load` lee cada documento y comprueba su hash."""
        db = _firestore(self._settings)
        for snapshot in db.collection("flow_specs").stream():
            data = snapshot.to_dict() or {}
            key = str(data.get("key", ""))
            version = str(data.get("version", ""))
            document = data.get("document")
            yield PublishedSpec(
                key=key,
                version=version,
                resolution=document.get("resolution") if isinstance(document, Mapping) else None,
                load=partial(self._load, key, version, str(data.get("content_hash", ""))),
            )

    def _load(self, key: str, version: str, content_hash: str) -> Mapping[str, Any]:
        """Lee el documento y comprueba que es el que se publicó; si no, no se sirve."""
        from ...composer.spec import FlowSpec
        from ...errors import IntegrityError

        document = self.get_version(key, version)
        if document is None:
            raise IntegrityError("falta el documento de una spec publicada", key=key)
        if FlowSpec.parse(document).content_hash != content_hash:
            raise IntegrityError("el contenido de la spec no coincide con el publicado", key=key)
        return document

    def list_all(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(entry.load() for entry in self.published())

    def list_versions(self, key: str) -> tuple[str, ...]:
        from ...composer.registry import parse_semver

        db = _firestore(self._settings)
        versions = [
            str((snapshot.to_dict() or {}).get("version", "0.0.0"))
            for snapshot in db.collection("flow_specs").where("key", "==", key).stream()
        ]
        versions.sort(key=parse_semver)
        return tuple(versions)


#: Ranuras biométricas (valores de `ArtifactSlot`); el resto va al depósito de documentos.
_BIOMETRIC_SLOTS: Final[frozenset[str]] = frozenset(
    {
        str(ArtifactSlot.SELFIE),
        str(ArtifactSlot.LIVENESS_VIDEO),
        str(ArtifactSlot.LIVENESS_REFERENCE),
    }
)


def _has_dot_segment(key: str) -> bool:
    """Indica si la clave tiene algún segmento `..` o `.`."""
    return any(part in {"..", "."} for part in key.replace("\\", "/").split("/"))


class GcsObjectStorage(ObjectStorage):
    """Artefactos en Cloud Storage con prefijo de tenant y CMEK, en dos depósitos."""

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @staticmethod
    def _scoped(tenant_id: TenantId, key: str) -> str:
        """Prefija con el tenant; una clave con segmentos `..` o `.` se rechaza."""
        if _has_dot_segment(key):
            raise TenantIsolationError(
                "la clave no puede salir del alcance del tenant", tenant_id=tenant_id.value
            )
        prefix = f"tenants/{tenant_id.value}/"
        cleaned = key.lstrip("/")
        return cleaned if cleaned.startswith(prefix) else prefix + cleaned

    @staticmethod
    def _in_scope(tenant_id: TenantId, key: str) -> bool:
        """La clave está bajo `tenants/<t>/` y no tiene segmentos `..` ni `.`."""
        return key.startswith(f"tenants/{tenant_id.value}/") and not _has_dot_segment(key)

    def _require_scope(self, tenant_id: TenantId, key: str) -> None:
        if not self._in_scope(tenant_id, key):
            raise TenantIsolationError(
                "la referencia apunta fuera del alcance del tenant", tenant_id=tenant_id.value
            )

    def _bucket_for_key(self, key: str) -> str:
        """Depósito de un objeto según la ranura que dice su clave (misma regla que en AWS).

        Se toma el último segmento, se corta en el primer ``-`` y, si es ``SELFIE``,
        ``LIVENESS_VIDEO`` o ``LIVENESS_REFERENCE``, va al depósito de biometría; lo demás,
        al de documentos. Depende solo de la clave: ninguna operación puede divergir.
        """
        slot = key.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[0]
        if slot in _BIOMETRIC_SLOTS:
            return self._settings.biometrics_bucket_name
        return self._settings.artifact_bucket

    def _all_buckets(self) -> tuple[str, ...]:
        """Los depósitos del adaptador, sin repetir (pueden ser el mismo)."""
        names = (self._settings.artifact_bucket, self._settings.biometrics_bucket_name)
        return tuple(dict.fromkeys(names))

    def _bucket(self, name: str) -> Any:
        return storage_client(self._settings.gcp_project).bucket(name)

    def _blob(self, key: str) -> Any:
        return self._bucket(self._bucket_for_key(key)).blob(key)

    def _signing_identity(self) -> dict[str, str]:
        """Argumentos para que la firma la haga IAM en nombre de la cuenta configurada."""
        account = self._settings.signer_service_account
        if not account:
            raise ConfigurationError(
                "falta OG_SIGNER_SERVICE_ACCOUNT: no hay cuenta con la que firmar las URL",
                variable="OG_SIGNER_SERVICE_ACCOUNT",
            )
        return {"service_account_email": account, "access_token": signing_access_token()}

    def put(
        self,
        tenant_id: TenantId,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectRef:
        import hashlib

        scoped = self._scoped(tenant_id, key)
        blob = self._blob(scoped)
        blob.metadata = {"tenant-id": tenant_id.value, **dict(metadata or {})}
        blob.upload_from_string(data, content_type=content_type)
        return ObjectRef.build(
            scheme="gs",
            bucket=self._bucket_for_key(scoped),
            key=scoped,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            content_type=content_type,
        )

    def get(self, tenant_id: TenantId, ref: ObjectRef) -> bytes:
        import hashlib

        from ...errors import IntegrityError, ObjectNotFoundError

        self._require_scope(tenant_id, ref.key)
        try:
            data: bytes = self._blob(ref.key).download_as_bytes()
        except Exception as exc:
            if not _has_class_name(exc, "NotFound"):
                raise
            raise ObjectNotFoundError("el objeto no existe", key=ref.key) from exc
        if hashlib.sha256(data).hexdigest() != ref.sha256:
            raise IntegrityError(
                "el sha256 del objeto no coincide con el declarado (invariante I6)", key=ref.key
            )
        return data

    def exists(self, tenant_id: TenantId, ref: ObjectRef) -> bool:
        if not self._in_scope(tenant_id, ref.key):
            return False
        blob = self._bucket(self._bucket_for_key(ref.key)).get_blob(ref.key)
        # Una marca de sellado (vacía) no es un artefacto.
        return blob is not None and blob.size != 0

    def presign_put(
        self,
        tenant_id: TenantId,
        key: str,
        *,
        ttl_seconds: int = 900,
        content_type: str = "application/octet-stream",
        max_bytes: int | None = None,
    ) -> PresignedUpload:
        from datetime import timedelta

        # Una sola escritura (generación 0: el objeto no existe). Queda firmada.
        required = {"x-goog-if-generation-match": "0"}
        if max_bytes is not None:
            # Cloud Storage rechaza (400) el PUT cuyo cuerpo quede fuera del rango, inclusive.
            required["x-goog-content-length-range"] = f"0,{max_bytes}"

        url: str = self._blob(self._scoped(tenant_id, key)).generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=ttl_seconds),
            method="PUT",
            content_type=content_type,
            headers=dict(required),
            **self._signing_identity(),
        )
        return PresignedUpload(url, {"Content-Type": content_type, **required})

    def presign_get(self, tenant_id: TenantId, ref: ObjectRef, *, ttl_seconds: int = 900) -> str:
        from datetime import timedelta

        self._require_scope(tenant_id, ref.key)
        url: str = self._blob(ref.key).generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=ttl_seconds),
            method="GET",
            **self._signing_identity(),
        )
        return url

    def delete_many(self, tenant_id: TenantId, refs: Sequence[ObjectRef]) -> int:
        """Borra **todas las generaciones** de cada clave pedida (y solo de ella).

        Devuelve cuántas claves quedaron sin ningún error de borrado (como en AWS). Las claves
        fuera del alcance del tenant se omiten.
        """
        done = 0
        for key in dict.fromkeys(r.key for r in refs if self._in_scope(tenant_id, r.key)):
            _, failed = self._purge_generations(
                self._bucket(self._bucket_for_key(key)), key, partial(operator.eq, key)
            )
            done += 0 if failed else 1
        return done

    def delete_prefix(self, tenant_id: TenantId, prefix: str) -> int:
        """Borra, en los dos depósitos, todas las generaciones bajo el prefijo del inquilino.

        Un prefijo con un segmento ``..`` o ``.`` se rechaza; uno vacío equivale a
        ``tenants/<t>/``. Si queda algún error de borrado lanza `OnboardingError`: no devuelve
        un conteo parcial. Una generación ya inexistente no cuenta.
        """
        scoped = self._scoped(tenant_id, prefix)
        # El prefijo es un directorio: `a/b` no alcanza a `a/bc`.
        if not scoped.endswith("/"):
            scoped += "/"
        tenant_prefix = f"tenants/{tenant_id.value}/"
        deleted = 0
        failed = 0
        for name in self._all_buckets():
            done, errors = self._purge_generations(
                self._bucket(name), scoped, lambda candidate: candidate.startswith(tenant_prefix)
            )
            deleted += done
            failed += errors
        if failed:
            raise OnboardingError(
                "no se pudieron borrar todos los objetos del prefijo",
                tenant_id=tenant_id.value,
                failed=failed,
                deleted=deleted,
            )
        return deleted

    def seal_upload(self, tenant_id: TenantId, key: str) -> None:
        """Escribe una marca vacía y borra todas las generaciones con contenido de la clave.

        Nunca borra otra marca: dos sellados a la vez no pueden dejar la clave abierta.

        Desde que la marca existe, `x-goog-if-generation-match: 0` rechaza cualquier carga del
        cliente (412). `custom_time` permite expirar las marcas con una regla de ciclo de vida.
        """
        scoped = self._scoped(tenant_id, key)
        bucket = self._bucket(self._bucket_for_key(scoped))
        marker = bucket.blob(scoped)
        marker.custom_time = utc_now()
        marker.upload_from_string(b"", content_type="application/octet-stream")
        _, failed = self._purge_generations(
            bucket, scoped, partial(operator.eq, scoped), spare_marks=True
        )
        if failed:
            raise OnboardingError(
                "no se pudo sellar la clave de subida", tenant_id=tenant_id.value, failed=failed
            )

    @staticmethod
    def _purge_generations(
        bucket: Any,
        prefix: str,
        keep: Callable[[str], bool],
        spare_marks: bool = False,
    ) -> tuple[int, int]:
        """Borra las generaciones bajo `prefix` cuyo nombre cumpla `keep`.

        Devuelve `(borradas, con_error)`. Las marcas de sellado (vacías) se borran pero no se
        cuentan; con `spare_marks` no se tocan.
        """
        deleted = 0
        failed = 0
        for blob in list(bucket.list_blobs(prefix=prefix, versions=True)):
            mark = getattr(blob, "size", None) == 0
            if not keep(blob.name) or (spare_marks and mark):
                continue
            try:
                bucket.delete_blob(blob.name, generation=blob.generation)
            except Exception as exc:
                if not _has_class_name(exc, "NotFound"):
                    failed += 1
                continue
            deleted += 0 if mark else 1
        return deleted, failed


#: Valores de `CryptoKeyVersionState` que importan aquí, por si llega el entero sin nombre.
_KMS_STATES: Final[Mapping[int, str]] = {
    1: "ENABLED",
    2: "DISABLED",
    3: "DESTROYED",
    4: "DESTROY_SCHEDULED",
}
#: Estados en los que el material ya no existe o tiene la destrucción programada.
_KMS_GONE: Final[frozenset[str]] = frozenset({"DESTROYED", "DESTROY_SCHEDULED"})


def _kms_state(state: Any) -> str:
    """Nombre del estado de una versión, venga como enum, entero o texto."""
    name = getattr(state, "name", None)
    if name is not None:
        return str(name)
    if isinstance(state, int):
        return _KMS_STATES.get(state, "UNKNOWN")
    return str(state)


def _kms_aad(tenant_id: TenantId, purpose: str) -> bytes:
    """AAD de Cloud KMS; cifrar y descifrar usan esta misma función."""
    return (
        f"tenant={escape_component(tenant_id.value)}|purpose={escape_component(purpose)}"
    ).encode()


class TinkKeyProvider(KeyProvider):
    """Material de clave con Tink sobre Cloud KMS.

    Limitaciones documentadas que este adaptador **no** puede resolver solo:

    - Tink no trae caché de material criptográfico; sin ella la latencia de
      KMS por operación hace inviable el sistema. Por eso el contenedor lo
      envuelve en `CachedKeyProvider`.
    - Cloud KMS **no permite destrucción inmediata**: el valor por defecto son
      30 días y es configurable, pero el mínimo configurable no está
      documentado. Verificarlo antes de comprometer un SLA de borrado.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def _key_name(self, tenant_id: TenantId) -> str:
        return f"{self._settings.kms_key_alias}/cryptoKeys/tenant-{tenant_id.value}"

    def data_key_for(self, tenant_id: TenantId, *, purpose: str = "field") -> tuple[bytes, bytes]:
        import os

        plaintext = os.urandom(32)
        # El AAD de Cloud KMS: el tenant va aquí, igual que en el
        # EncryptionContext de AWS KMS.
        aad = _kms_aad(tenant_id, purpose)
        response = kms_client().encrypt(
            request={
                "name": self._key_name(tenant_id),
                "plaintext": plaintext,
                "additional_authenticated_data": aad,
            }
        )
        return plaintext, bytes(response.ciphertext)

    def unwrap(self, tenant_id: TenantId, wrapped_key: bytes, *, purpose: str = "field") -> bytes:
        try:
            response = kms_client().decrypt(
                request={
                    "name": self._key_name(tenant_id),
                    "ciphertext": wrapped_key,
                    "additional_authenticated_data": _kms_aad(tenant_id, purpose),
                }
            )
        except Exception as exc:
            raise DecryptionError(
                "no se pudo desenvolver la clave para este tenant", tenant_id=tenant_id.value
            ) from exc
        return bytes(response.plaintext)

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        raise NotImplementedError(
            "Cloud KMS no expone derivación de clave determinista. Falta decidir de dónde sale el "
            "material estable para firma y beacons: (a) un secreto por tenant en Secret Manager, "
            "que añade una dependencia de disponibilidad al camino de lectura; (b) una clave "
            "envuelta persistida junto al tenant y desenvuelta al arrancar. La segunda es más "
            "barata pero exige decidir qué pasa cuando se rota."
        )

    def rotate(self, tenant_id: TenantId) -> str:
        response = kms_client().create_crypto_key_version(
            request={"parent": self._key_name(tenant_id)}
        )
        return str(response.name).rsplit("/", 1)[-1]

    def shred_tenant_key(self, tenant_id: TenantId) -> bool:
        """Programa la destrucción. **No es inmediata**: 30 días por defecto."""
        client = kms_client()
        versions = client.list_crypto_key_versions(request={"parent": self._key_name(tenant_id)})
        destroyed = 0
        for version in versions:
            # Una versión deshabilitada se puede volver a habilitar: también se destruye.
            if _kms_state(version.state) in {"ENABLED", "DISABLED"}:
                client.destroy_crypto_key_version(request={"name": version.name})
                destroyed += 1
        return destroyed > 0

    def is_shredded(self, tenant_id: TenantId) -> bool:
        client = kms_client()
        versions = list(
            client.list_crypto_key_versions(request={"parent": self._key_name(tenant_id)})
        )
        # Sin versiones no hubo destrucción que comprobar.
        return bool(versions) and all(_kms_state(v.state) in _KMS_GONE for v in versions)


class TinkFieldCipher(FieldCipher):
    """Cifrado por atributo con Tink.

    **No hay equivalente del AWS Database Encryption SDK.** Tink cubre el
    cifrado de sobre y el AAD, pero no la firma del registro completo, ni los
    atributos firmados-pero-no-cifrados, ni los *searchable encryption
    beacons*. Los beacons se reimplementan como HMAC determinista con clave
    por tenant, asumiendo el análisis de fuga de frecuencia.
    """

    __slots__ = ("_keys", "_settings")

    def __init__(self, settings: Settings, key_provider: KeyProvider) -> None:
        self._settings = settings
        self._keys = key_provider

    def encrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError(
            "Falta decidir cómo se firma el registro completo, que Tink no cubre. Las opciones "
            "son: (a) firmar el documento entero con una clave MAC por tenant, lo que obliga a "
            "reescribir la firma en cada actualización parcial; (b) firmar por campo, que "
            "multiplica el tamaño del documento. La primera opción choca con las escrituras "
            "parciales de Firestore, que son el patrón normal aquí."
        )

    def decrypt_item(
        self, tenant_id: TenantId, item: Mapping[str, Any], *, record_id: str | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError(
            "Simétrico a encrypt_item: depende de la misma decisión sobre la firma del registro."
        )

    def beacon(self, tenant_id: TenantId, field_name: str, value: str) -> str:
        import hashlib
        import hmac

        key = self._keys.derive_key(tenant_id, purpose="beacon")
        # Igual que en `EnvelopeFieldCipher.beacon`: solo se escapa el nombre.
        message = f"{escape_component(field_name)}={value}"
        digest = hmac.new(key, message.encode(), hashlib.sha256).hexdigest()
        return f"{tenant_id.value}#{digest[:32]}"


class SecretManagerProvider(SecretsProvider):
    """Secretos en GCP Secret Manager.

    Advertencia de cuota: **600 lecturas/min por proyecto**. Por eso
    `ConfigProvider` es un puerto distinto y la configuración no vive aquí.
    """

    __slots__ = ("_settings",)

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def get_secret(self, name: str, *, version: str = "latest") -> str:
        project = self._settings.gcp_project
        try:
            response = secret_manager_client().access_secret_version(
                request={"name": f"projects/{project}/secrets/{name}/versions/{version}"}
            )
        except Exception as exc:
            raise ConfigurationError(
                "el secreto no existe o no es accesible", secret_name=name
            ) from exc
        return str(response.payload.data.decode("utf-8"))

    def get_secret_json(self, name: str, *, version: str = "latest") -> Mapping[str, object]:
        import json

        parsed = json.loads(self.get_secret(name, version=version))
        if not isinstance(parsed, dict):
            raise ConfigurationError("el secreto JSON debe ser un objeto", secret_name=name)
        return parsed

    def rotate(self, name: str) -> str:
        raise NotImplementedError(
            "La rotación automática de credenciales **no es gestionada** en GCP: Secret Manager "
            "solo emite una notificación por Pub/Sub y el rotador lo escribe el equipo. Falta "
            "decidir dónde vive ese rotador (Cloud Run job, Cloud Function) y cuál es el protocolo "
            "de dos fases con el proveedor externo para no invalidar la credencial en uso."
        )


__all__ = [
    "FirestoreCapabilityRegistry",
    "FirestoreFlowSpecRepository",
    "FirestoreIdempotencyStore",
    "FirestoreMutexLock",
    "FirestoreSessionRepository",
    "GcsObjectStorage",
    "SecretManagerProvider",
    "TinkFieldCipher",
    "TinkKeyProvider",
]
