"""Cableado de Google: el contenedor real sobre dobles de Firestore, GCS, KMS y Pub/Sub.

El OCR, la MRZ y el modelo de lenguaje son los adaptadores reales de Google, sobre dobles de los
clientes de Document AI y de Vertex. La alineación y la detección de falsificación van en memoria:
necesitan OpenCV y modelos. Google opera «solo documento», así que el flujo que se completa no
tiene prueba de vida ni selfie.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

jwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")
pytest.importorskip("fastapi")

from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from gcp_field_crypto_fake import RING, FakeKms, State  # noqa: E402
from gcp_firestore_fake import FakeFirestore, InvalidArgument, PermissionDenied  # noqa: E402
from gcp_firestore_review_fake import ReviewFirestore  # noqa: E402
from image_headers import jpeg_bytes  # noqa: E402
from test_gcp_ai import _document, _FakeAnthropic, _FakeDocumentAi, _tool  # noqa: E402
from test_gcp_persistence import _Gcs  # noqa: E402

from onboarding_generico.adapters.gcp import (  # noqa: E402
    ai,
    field_crypto,
    human_review,
    orchestration,
    persistence,
    tenant_config,
)
from onboarding_generico.adapters.gcp.identity import GoogleTokenVerifier  # noqa: E402
from onboarding_generico.adapters.inmemory import (  # noqa: E402
    InMemoryDocumentAlignment,
    InMemoryForgeryDetection,
)
from onboarding_generico.application import purge_tenant_data  # noqa: E402
from onboarding_generico.config import load_settings  # noqa: E402
from onboarding_generico.container import Container, build_container  # noqa: E402
from onboarding_generico.domain.enums import Capability, EvidenceKind, SessionState  # noqa: E402
from onboarding_generico.domain.tenancy import REQUESTER_ACTIONS  # noqa: E402
from onboarding_generico.domain.value_objects import (  # noqa: E402
    ObjectRef,
    ProviderRef,
    SessionId,
    TenantId,
    utc_now,
)
from onboarding_generico.errors import DomainError, MissingDependencyError  # noqa: E402
from onboarding_generico.handlers.gcp import entrypoints as gcp  # noqa: E402
from onboarding_generico.handlers.gcp import jobs  # noqa: E402

ACME = TenantId("acme")
GLOBEX = TenantId("globex")
REQUESTER = "100000000000000000001"
REVIEWER = "100000000000000000002"
ISSUER = "https://accounts.google.com"
AUDIENCE = "onboarding-generico"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
MRZ = (
    "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
)
CLAIMS = {
    "first_name": "ANNA MARIA",
    "last_name": "ERIKSSON",
    "id_number": "D23145890",
    "birth_date": "1974-08-12",
    "expiry_date": "2012-04-15",
    "issuing_state": "UTO",
    "nationality": "UTO",
    "sex": "F",
}
#: Lo que el OCR lee del anverso: los datos impresos y la MRZ. Todo es inventado.
OCR_LINES = (
    "NOMBRES ANNA MARIA",
    "APELLIDOS ERIKSSON",
    "N D23145890",
    "NACIMIENTO 12.08.1974",
    "VENCE 15.04.2012",
    "SEXO F",
    "EMISOR UTO",
    "NACIONALIDAD UTO",
    *MRZ.split("\n"),
)
IMAGE = jpeg_bytes(1200, 800)
ENV = {
    "OG_CLOUD_PROVIDER": "gcp",
    "OG_GCP_PROJECT": "p",
    "OG_FIRESTORE_DATABASE": "operacion",
    "OG_FIRESTORE_PLATFORM_DATABASE": "plataforma",
    "OG_REGION": "us-central1",
    "OG_LOG_LEVEL": "CRITICAL",
    "OG_ARTIFACT_BUCKET": "docs",
    "OG_BIOMETRICS_BUCKET": "bio",
    "OG_KMS_KEY_ALIAS": RING,
    "OG_SIGNER_SERVICE_ACCOUNT": "firma@example.invalid",
    "OG_OIDC_ISSUER": ISSUER,
    "OG_OIDC_JWKS_URI": "https://www.googleapis.com/oauth2/v3/certs",
    "OG_OIDC_AUDIENCE": AUDIENCE,
    "OG_TENANT_IDS": "acme",
    "OG_DEDICATED_KEY_TENANTS": "globex",
    "OG_DOCUMENTAI_PROCESSOR_ID": "proc-1",
    "OG_VERTEX_MODEL_ID": "modelo-de-prueba",
}


class _Publisher:
    def __init__(self) -> None:
        self.topics: list[str] = []

    def publish(self, topic: str, **kwargs: Any) -> Any:
        self.topics.append(topic)
        return SimpleNamespace(result=lambda timeout: "1")


class _Cloud:
    def __init__(self) -> None:
        self.db = FakeFirestore()
        #: La base de plataforma: el runtime solo puede leerla.
        self.platform = FakeFirestore()
        # La cola de revisión necesita consultas ordenadas: otra vista de los mismos documentos.
        self.reviews = ReviewFirestore()
        self.reviews.docs = self.db.docs
        self.gcs = _Gcs()
        self.kms = FakeKms(ACME.value, GLOBEX.value)
        self.publisher = _Publisher()
        self.documentai = _FakeDocumentAi(_document([(line, []) for line in OCR_LINES]))
        self.vertex = _FakeAnthropic(_tool(CLAIMS))


@pytest.fixture()
def cloud(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Cloud]:
    fake = _Cloud()
    db = fake.db
    databases = {"operacion": db, "plataforma": fake.platform}

    def client(project: str, database: str = "(default)") -> FakeFirestore:
        return databases[database]

    for module in (persistence, tenant_config, field_crypto):
        monkeypatch.setattr(module, "firestore_client", client)
    for module in (persistence, field_crypto):
        # Cada base confirma sus propias transacciones: sobre la de plataforma, en solo lectura,
        # fallan.
        monkeypatch.setattr(
            module, "firestore_transactional", lambda fn: lambda tx: tx.database.run(fn, tx)
        )
    monkeypatch.setattr(human_review, "firestore_client", lambda *a: fake.reviews)
    monkeypatch.setattr(human_review, "firestore_transactional", fake.reviews.transactional)
    monkeypatch.setattr(persistence, "storage_client", lambda project: fake.gcs)
    monkeypatch.setattr(persistence, "signing_access_token", lambda: "token-de-prueba")
    monkeypatch.setattr(field_crypto, "kms_client", lambda: fake.kms)
    monkeypatch.setattr(orchestration, "publisher_client", lambda: fake.publisher)
    monkeypatch.setattr(ai, "documentai_client", lambda location: fake.documentai)
    monkeypatch.setattr(ai, "require", lambda module, package: fake.vertex)
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    yield fake
    gcp.reset_container(None)


def _document_only(spec: Mapping[str, Any]) -> dict[str, Any]:
    """La plantilla sin prueba de vida, comparación facial ni selfie."""
    document = copy.deepcopy(dict(spec))
    document["required_artifacts"] = [
        a for a in document["required_artifacts"] if a["slot"] != "SELFIE"
    ]
    document["steps"] = [
        s for s in document["steps"] if not s["id"].startswith(("liveness", "biometric"))
    ]
    # El emisor `MIDDLEWARE` no admite Bolivia: la variante es solo para México.
    document["resolution"]["countries"] = ["MX"]
    policy = document["decision_policy"]
    policy["issuer"] = "MIDDLEWARE"
    policy["rules"] = [r for r in policy["rules"] if "data_extraction_ocr" in r["when"]]
    return document


def _seed(cloud: _Cloud, flow_spec: Mapping[str, Any], *, document_only: bool = True) -> None:
    """Lo que escribiría el alta de inquilinos, con los propios adaptadores de Google.

    Al terminar, la base de plataforma queda en solo lectura, como la ven la API y la purga.
    """
    settings = load_settings()
    config = tenant_config.FirestoreConfigProvider(settings)
    authorization = tenant_config.FirestoreAuthorizationProvider(settings)
    for tenant in (ACME, GLOBEX):
        config.put_tenant_config(
            tenant,
            {
                "jurisdiction": "MX",
                "decision_issuer": "MIDDLEWARE",
                "tier": "premium" if tenant == GLOBEX else "standard",
            },
        )
    authorization.put_grant(REQUESTER, ACME, REQUESTER_ACTIONS)
    authorization.put_grant(REVIEWER, ACME, ["review:read", "review:resolve"])
    authorization.put_grant("svc-gdpr", ACME, ["tenant:purge"])
    capabilities = persistence.FirestoreCapabilityRegistry(settings)
    for capability, provider in (
        (Capability.DOCUMENT_ALIGNMENT, "opencv_alignment"),
        (Capability.OCR_DOCUMENT, "documentai_ocr"),
        (Capability.MRZ_PARSE, "local_mrz"),
        (Capability.EXTRACTION_SEMANTIC, "claude_primary"),
        (Capability.VALIDATION_CROSSFIELD, "internal_crossfield"),
        (Capability.BIOMETRICS_LIVENESS, "saas_liveness"),
        (Capability.BIOMETRICS_FACEMATCH, "insightface_match"),
    ):
        capabilities.register_provider(
            capability,
            ProviderRef(provider_id=provider, version="1.0.0"),
            countries=["*"],
            document_types=["*"],
        )
        capabilities.bind_tenant(ACME, capability, primary=provider)
    persistence.FirestoreFlowSpecRepository(settings).publish(
        _document_only(flow_spec) if document_only else dict(flow_spec)
    )
    for subject in (REQUESTER, REVIEWER):
        document_id = tenant_config.platform_document_id(f"google/clients/{subject}/tenant_id")
        platform = persistence.firestore_client(
            settings.gcp_project, settings.firestore_platform_database
        )
        platform.collection("platform_config").document(document_id).set({"value": "acme"})
    cloud.platform.read_only = True


def _with_local_providers(container: Container) -> Container:
    return replace(
        container,
        alignment=InMemoryDocumentAlignment(),
        forgery=InMemoryForgeryDetection(),
    )


def _jwks(url: str) -> Mapping[str, Any]:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    return {"keys": [{**jwk, "kid": "k1", "use": "sig"}]}


def _token(subject: str) -> str:
    import time

    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": subject, "iat": now, "exp": now + 600}
    return str(jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"}))


def _post(app: Any, path: str, body: Mapping[str, Any], subject: str) -> tuple[int, dict[str, Any]]:
    payload = json.dumps(dict(body)).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-forwarded-authorization", f"Bearer {_token(subject)}".encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 443),
    }
    sent: list[dict[str, Any]] = []

    async def run() -> None:
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                await asyncio.sleep(3600)
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app(scope, receive, send)

    asyncio.run(run())
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(status), json.loads(raw) if raw else {}


def test_the_container_is_wired_with_the_google_adapters(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document)
    container = build_container()
    described = container.describe()
    expected = {
        "sessions": "FirestoreSessionRepository",
        "storage": "GcsObjectStorage",
        "keys": "FirestoreKeyProvider",
        "cipher": "AesGcmFieldCipher",
        "config": "FirestoreConfigProvider",
        "authorization": "FirestoreAuthorizationProvider",
        "human_review": "FirestoreHumanReview",
        "events": "PubSubBus",
        "mrz": "LocalMrzReader",
        "ocr": "DocumentAiOcr",
        "llm": "ClaudeOnVertexLlm",
    }
    assert {name: described[name] for name in expected} == expected
    assert container.alignment._storage is container.storage  # type: ignore[attr-defined]
    # La MRZ se localiza con el mismo OCR, y el proveedor de claves usa la caché que la
    # purga invalida: con otra, el material destruido seguiría sirviendo hasta caducar.
    assert container.mrz._ocr is container.ocr  # type: ignore[attr-defined]
    assert container.ocr._storage is container.storage  # type: ignore[attr-defined]
    assert container.llm._storage is container.storage  # type: ignore[attr-defined]
    assert container.keys._cache is container.key_cache  # type: ignore[attr-defined]
    resolved = container.spec_registry.resolve(
        tenant_id=ACME.value, country="MX", document_type="INE_2019"
    )
    assert resolved.spec.name == "Standard-eKYC-Latam"


def test_the_runtime_reads_the_platform_database_and_cannot_write_it(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document)
    container = build_container()
    collections = {path.split("/")[0] for path in cloud.platform.docs}
    assert collections == {"tenants", "catalog", "flow_specs", "platform_config"}
    assert not cloud.db.docs
    before = copy.deepcopy(cloud.platform.docs)

    authorization = tenant_config.FirestoreAuthorizationProvider(container.settings)
    with pytest.raises(PermissionDenied):
        authorization.put_grant(REQUESTER, GLOBEX, ["tenant:purge"])
    with pytest.raises(PermissionDenied):
        persistence.FirestoreCapabilityRegistry(container.settings).bind_tenant(
            ACME, Capability.MRZ_PARSE, primary="otro"
        )
    other = _document_only(flow_spec_document)
    other["version"] = "9.9.9"
    with pytest.raises(PermissionDenied):
        persistence.FirestoreFlowSpecRepository(container.settings).publish(other)
    assert cloud.platform.docs == before


def test_no_write_path_of_the_double_reaches_the_read_only_platform(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document)
    platform = persistence.firestore_client("p", "plataforma")
    reference = platform.collection("platform_config").document("x")
    before = copy.deepcopy(cloud.platform.docs)

    def _write(tx: Any) -> None:
        tx.set(reference, {"value": "globex"})

    with pytest.raises(PermissionDenied):
        persistence.firestore_transactional(_write)(platform.transaction())
    # Tampoco a través de una transacción de la base de operación.
    with pytest.raises(InvalidArgument):
        persistence.firestore_transactional(_write)(cloud.db.transaction())
    batch = platform.batch()
    for attempt in (
        lambda: reference.update({"value": "globex"}),
        lambda: batch.set(reference, {"value": "globex"}),
        lambda: batch.update(reference, {"value": "globex"}),
        lambda: batch.delete(reference),
        batch.commit,
    ):
        with pytest.raises(PermissionDenied):
            attempt()
    assert cloud.platform.docs == before


def test_every_tenant_has_its_own_kms_key_whatever_its_tier(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document)
    container = build_container()
    for tenant in (ACME, GLOBEX):
        container.cipher.encrypt_item(tenant, {"first_name": "ANNA"}, record_id="r")
        stored = cloud.db.docs[f"tenants/{tenant.value}/keys/0000000001"]
        assert stored["kms_key_name"] == f"{RING}/cryptoKeys/tenant-{tenant.value}"


def _serve() -> tuple[Container, Any]:
    container = _with_local_providers(build_container())
    gcp.reset_container(container)
    gcp.reset_token_verifier(
        GoogleTokenVerifier(
            issuer=ISSUER,
            audience=AUDIENCE,
            jwks_uri=container.settings.oidc_jwks_uri,
            config=container.config,
            fetch_jwks=_jwks,
        )
    )
    return container, gcp.create_app()


def _send_front(container: Container, app: Any) -> tuple[str, dict[str, Any]]:
    session_id, status, submitted = _post_front(container, app)
    assert status == 200, submitted
    return session_id, submitted


def _post_front(container: Container, app: Any) -> tuple[str, int, dict[str, Any]]:
    """Abre la sesión, sube el anverso y lo procesa con los proveedores de Google."""
    status, started = _post(
        app,
        "/v1/sessions",
        {"subject_ref": "subj-1", "country": "MX", "document_type": "INE_2019"},
        REQUESTER,
    )
    assert status == 201, started
    session_id = started["session_id"]
    assert {"DOC_FRONT", "DOC_BACK"} <= {t["slot"] for t in started["upload_targets"]}
    assert started["upload_targets"][0]["url"] == "https://example.invalid/u"

    key = f"sessions/{session_id}/DOC_FRONT"
    ref = container.storage.put(ACME, key, IMAGE, content_type="image/jpeg")
    assert isinstance(ref, ObjectRef) and ref.bucket == "docs"
    status, submitted = _post(
        app,
        f"/v1/sessions/{session_id}/artifacts",
        {
            "slot": "DOC_FRONT",
            "object_key": key,
            "sha256": hashlib.sha256(IMAGE).hexdigest(),
            "size_bytes": len(IMAGE),
        },
        REQUESTER,
    )
    return session_id, status, submitted


def test_a_document_only_onboarding_from_start_to_purge(
    cloud: _Cloud, flow_spec_document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(cloud, flow_spec_document)
    container, app = _serve()
    # Una fecha distinta de la impresa y de la de la MRZ: el cruce falla y se pide revisión.
    cloud.vertex.content = _tool({**CLAIMS, "birth_date": "1980-01-01"})
    session_id, submitted = _send_front(container, app)
    assert "birth_date" in submitted["cross_check"]["discrepancies"]
    assert cloud.documentai.requests[0]["name"] == ("projects/p/locations/us/processors/proc-1")
    assert cloud.vertex.calls[0]["model"] == "modelo-de-prueba"
    assert cloud.vertex.clients[0] == {"region": "us", "project_id": "p"}

    status, decided = _post(app, f"/v1/sessions/{session_id}/decision", {}, REQUESTER)
    assert status == 200, decided
    assert decided["outcome"] == "MANUAL_REVIEW"
    assert cloud.publisher.topics

    status, case = _post(app, "/v1/reviews:next", {}, REVIEWER)
    assert status == 200, case
    assert case["case_id"] == decided["review_case_id"]
    status, resolved = _post(
        app,
        "/v1/reviews:resolve",
        {"case_id": case["case_id"], "outcome": "REJECTED"},
        REVIEWER,
    )
    assert status == 200, resolved

    # La identidad se guardó cifrada, con la clave del inquilino envuelta por su llave.
    persisted = repr(cloud.db.docs)
    assert "ERIKSSON" not in persisted and "D23145890" not in persisted
    assert "tenants/acme/keys/0000000001" in cloud.db.docs

    # La baja exige un comercio suspendido.
    with pytest.raises(DomainError):
        gcp.purge_job({"tenant_id": "acme", "shred_tenant_key": True})
    stored = dict(container.config.get_tenant_config(ACME))
    cloud.platform.read_only = False  # lo escribe quien opera el alta, no la purga
    tenant_config.FirestoreConfigProvider(container.settings).put_tenant_config(
        ACME, {**stored, "active": False, "suspension_id": "r1"}
    )
    cloud.platform.read_only = True

    # Con el plazo vigente, la baja conserva el expediente decidido y la clave del inquilino.
    withheld = gcp.purge_job({"tenant_id": "acme", "shred_tenant_key": True})
    assert withheld["key_withheld"] is True and withheld["key_shredded"] is False
    assert withheld["failed"] == [] and [r["session_id"] for r in withheld["retained"]] == [
        session_id
    ]
    assert not container.keys.is_shredded(ACME)

    # Vencido el plazo desde el fin de la relación, repetir la baja destruye la clave.
    subject = container.sessions.get(ACME, SessionId(session_id)).subject.value
    status, noticed = _post(
        app,
        "/v1/subjects:relationship-ended",
        {"subject_ref": subject, "ended_at": utc_now().isoformat()},
        REQUESTER,
    )
    assert status == 200, noticed
    assert noticed == {
        "updated": [session_id],
        "unchanged": [],
        "undecided": [],
        "later_relationship": [],
        "unreadable": [],
    }
    later = utc_now() + timedelta(days=4_000)
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: later)
    assert gcp.purge_job({"tenant_id": "acme", "shred_tenant_key": True})["key_shredded"]
    assert container.keys.is_shredded(ACME)
    versions = cloud.kms.versions[f"{RING}/cryptoKeys/tenant-acme"]
    assert [v.state for v in versions] == [State.DESTROY_SCHEDULED]
    assert not container.keys.is_shredded(GLOBEX)


@pytest.mark.parametrize(
    ("unread", "outcome"),
    [("", "APPROVED"), ("SEXO F", "MANUAL_REVIEW")],
    ids=["all-backed-by-the-ocr", "one-invented"],
)
def test_an_invented_field_never_approves_on_its_own(
    cloud: _Cloud, flow_spec_document: dict[str, Any], unread: str, outcome: str
) -> None:
    _seed(cloud, flow_spec_document)
    container, app = _serve()
    # El modelo afirma el dato aunque el OCR no lo haya leído.
    cloud.documentai.document = _document([(line, []) for line in OCR_LINES if line != unread])
    session_id, submitted = _send_front(container, app)
    assert submitted["cross_check"]["discrepancies"] == []

    status, decided = _post(app, f"/v1/sessions/{session_id}/decision", {}, REQUESTER)
    assert status == 200, decided
    assert decided["outcome"] == outcome, decided
    [evidence] = [
        e
        for e in container.sessions.get(ACME, SessionId(session_id)).evidences
        if e.kind is EvidenceKind.SEMANTIC_EXTRACTION
    ]
    assert evidence.scores["min_field_confidence"] == (1.0 if outcome == "APPROVED" else 0.0)


def test_without_a_model_the_jobs_and_the_erasure_request_still_work(
    cloud: _Cloud, flow_spec_document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OG_VERTEX_MODEL_ID")
    monkeypatch.setenv("OG_VERTEX_LOCATION", "mal formada")
    _seed(cloud, flow_spec_document)
    container = build_container()
    gcp.reset_container(container)
    session_id = _open_session(container)

    assert jobs.main(["expire"]) == 0
    assert jobs.main(["retention-sweep"]) == 0
    assert jobs.main(["purge", "--tenant-id", "acme", "--session-id", session_id.value]) == 0
    assert container.sessions.get(ACME, session_id).state is SessionState.PURGED
    assert set(cloud.gcs.bucket("docs").objects.values()) == {b""}


def test_without_a_model_an_onboarding_fails_and_approves_nothing(
    cloud: _Cloud, flow_spec_document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OG_VERTEX_MODEL_ID")
    _seed(cloud, flow_spec_document)
    container, app = _serve()

    session_id, status, body = _post_front(container, app)
    assert status == 500 and body["error"]["code"] == "OG_CONFIGURATION", (status, body)
    assert "modelo de Claude" in body["error"]["message"], body
    assert cloud.vertex.calls == []
    status, decided = _post(app, f"/v1/sessions/{session_id}/decision", {}, REQUESTER)
    assert status == 409 and "outcome" not in decided, (status, decided)


def test_a_flow_that_requires_a_face_is_never_approved_on_google(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document, document_only=False)
    container, app = _serve()
    session_id, _ = _send_front(container, app)

    status, liveness = _post(app, f"/v1/sessions/{session_id}/liveness", {}, REQUESTER)
    assert status == 502 and "OG_PROVIDER_UNAVAILABLE" in json.dumps(liveness), (status, liveness)
    status, decided = _post(app, f"/v1/sessions/{session_id}/decision", {}, REQUESTER)
    assert status == 409 and decided["error"]["code"] == "OG_DOMAIN", (status, decided)
    with pytest.raises(MissingDependencyError):
        ref = ObjectRef.build(scheme="gs", bucket="docs", key="k", sha256="0" * 64)
        container.face_match.compare(ACME, ref, ref)


def _open_session(container: Container) -> SessionId:
    """Sesión abierta con una foto subida y sin decidir."""
    from onboarding_generico.application import StartSession, StartSessionCommand

    started = StartSession(container).execute(
        StartSessionCommand(
            tenant_id="acme",
            subject_ref="subj-2",
            country="MX",
            document_type="INE_2019",
            principal=REQUESTER,
        )
    )
    session_id = SessionId(started.session_id)
    container.storage.put(ACME, f"sessions/{session_id.value}/DOC_FRONT", b"foto")
    return session_id


def test_the_batch_jobs_purge_an_abandoned_session(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(cloud, flow_spec_document)
    container = build_container()
    gcp.reset_container(container)
    session_id = _open_session(container)

    assert gcp.expire_sessions_job()["results"][0]["expired_count"] == 0
    assert gcp.purge_job({"tenant_id": "acme", "session_id": session_id.value})["failed"] == []

    assert container.sessions.get(ACME, session_id).state is SessionState.PURGED
    # Solo quedan las marcas vacías que sellan las direcciones de subida.
    assert set(cloud.gcs.bucket("docs").objects.values()) == {b""}
    assert gcp.retention_sweep_job()["results"][0]["failed"] == []
