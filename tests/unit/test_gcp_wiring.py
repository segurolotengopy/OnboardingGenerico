"""Cableado de Google: el contenedor real sobre dobles de Firestore, GCS, KMS y Pub/Sub.

El OCR, la extracción, la MRZ, la alineación y la detección de falsificación se sustituyen por
los adaptadores en memoria: los de Google llegan con el tramo de IA y los locales necesitan
OpenCV y modelos. Google opera «solo documento», así que el flujo no tiene prueba de vida ni
selfie.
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
from gcp_firestore_fake import FakeFirestore  # noqa: E402
from gcp_firestore_review_fake import ReviewFirestore  # noqa: E402
from test_gcp_persistence import _Gcs  # noqa: E402

from onboarding_generico.adapters.gcp import (  # noqa: E402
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
    InMemoryLlm,
    InMemoryMrzReader,
    InMemoryOcrProvider,
)
from onboarding_generico.application import purge_tenant_data  # noqa: E402
from onboarding_generico.config import load_settings  # noqa: E402
from onboarding_generico.container import Container, build_container  # noqa: E402
from onboarding_generico.domain.enums import Capability, SessionState  # noqa: E402
from onboarding_generico.domain.tenancy import REQUESTER_ACTIONS  # noqa: E402
from onboarding_generico.domain.value_objects import (  # noqa: E402
    ObjectRef,
    ProviderRef,
    SessionId,
    TenantId,
    utc_now,
)
from onboarding_generico.handlers.gcp import entrypoints as gcp  # noqa: E402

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
ENV = {
    "OG_CLOUD_PROVIDER": "gcp",
    "OG_GCP_PROJECT": "p",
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
        # La cola de revisión necesita consultas ordenadas: otra vista de los mismos documentos.
        self.reviews = ReviewFirestore()
        self.reviews.docs = self.db.docs
        self.gcs = _Gcs()
        self.kms = FakeKms(ACME.value, GLOBEX.value)
        self.publisher = _Publisher()


@pytest.fixture()
def cloud(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Cloud]:
    fake = _Cloud()
    db = fake.db
    for module in (persistence, tenant_config, field_crypto):
        monkeypatch.setattr(module, "firestore_client", lambda *a: db)
    for module in (persistence, field_crypto):
        monkeypatch.setattr(module, "firestore_transactional", lambda fn: lambda tx: db.run(fn, tx))
    monkeypatch.setattr(human_review, "firestore_client", lambda *a: fake.reviews)
    monkeypatch.setattr(human_review, "firestore_transactional", fake.reviews.transactional)
    monkeypatch.setattr(persistence, "storage_client", lambda project: fake.gcs)
    monkeypatch.setattr(persistence, "signing_access_token", lambda: "token-de-prueba")
    monkeypatch.setattr(field_crypto, "kms_client", lambda: fake.kms)
    monkeypatch.setattr(orchestration, "publisher_client", lambda: fake.publisher)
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


def _seed(flow_spec: Mapping[str, Any]) -> None:
    """Lo que escribiría el alta de inquilinos, con los propios adaptadores de Google."""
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
    ):
        capabilities.register_provider(
            capability,
            ProviderRef(provider_id=provider, version="1.0.0"),
            countries=["*"],
            document_types=["*"],
        )
        capabilities.bind_tenant(ACME, capability, primary=provider)
    persistence.FirestoreFlowSpecRepository(settings).publish(_document_only(flow_spec))
    for subject in (REQUESTER, REVIEWER):
        document_id = tenant_config.platform_document_id(f"google/clients/{subject}/tenant_id")
        settings_db = persistence.firestore_client(settings.gcp_project, "(default)")
        settings_db.collection("platform_config").document(document_id).set({"value": "acme"})


def _with_local_providers(container: Container) -> Container:
    return replace(
        container,
        ocr=InMemoryOcrProvider(),
        mrz=InMemoryMrzReader(),
        llm=InMemoryLlm(),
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
    _seed(flow_spec_document)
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
    }
    assert {name: described[name] for name in expected} == expected
    assert container.alignment._storage is container.storage  # type: ignore[attr-defined]
    # La MRZ se localiza con el mismo OCR, y el proveedor de claves usa la caché que la
    # purga invalida: con otra, el material destruido seguiría sirviendo hasta caducar.
    assert container.mrz._ocr is container.ocr  # type: ignore[attr-defined]
    assert container.keys._cache is container.key_cache  # type: ignore[attr-defined]
    resolved = container.spec_registry.resolve(
        tenant_id=ACME.value, country="MX", document_type="INE_2019"
    )
    assert resolved.spec.name == "Standard-eKYC-Latam"


def test_every_tenant_has_its_own_kms_key_whatever_its_tier(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(flow_spec_document)
    container = build_container()
    for tenant in (ACME, GLOBEX):
        container.cipher.encrypt_item(tenant, {"first_name": "ANNA"}, record_id="r")
        stored = cloud.db.docs[f"tenants/{tenant.value}/keys/0000000001"]
        assert stored["kms_key_name"] == f"{RING}/cryptoKeys/tenant-{tenant.value}"


def test_a_document_only_onboarding_from_start_to_purge(
    cloud: _Cloud, flow_spec_document: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(flow_spec_document)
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
    app = gcp.create_app()

    status, started = _post(
        app,
        "/v1/sessions",
        {"subject_ref": "subj-1", "country": "MX", "document_type": "INE_2019"},
        REQUESTER,
    )
    assert status == 201, started
    session_id = started["session_id"]
    assert {t["slot"] for t in started["upload_targets"]} == {"DOC_FRONT", "DOC_BACK"}
    assert started["upload_targets"][0]["url"] == "https://example.invalid/u"

    data = b"imagen-frontal"
    key = f"sessions/{session_id}/DOC_FRONT"
    ref = container.storage.put(ACME, key, data, content_type="image/jpeg")
    assert isinstance(ref, ObjectRef) and ref.bucket == "docs"
    container.ocr.script(ref, MRZ)  # type: ignore[attr-defined]
    container.mrz.script(ref, MRZ)  # type: ignore[attr-defined]
    # Una fecha distinta de la de la MRZ: el cruce falla y la decisión pide revisión.
    container.llm.script("MX/INE_2019", {**CLAIMS, "birth_date": "1980-01-01"})  # type: ignore[attr-defined]
    status, submitted = _post(
        app,
        f"/v1/sessions/{session_id}/artifacts",
        {
            "slot": "DOC_FRONT",
            "object_key": key,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
        },
        REQUESTER,
    )
    assert status == 200, submitted
    assert "birth_date" in submitted["cross_check"]["discrepancies"]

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

    # Con el plazo vigente, la baja conserva el expediente decidido y la clave del inquilino.
    withheld = gcp.purge_job({"tenant_id": "acme", "shred_tenant_key": True})
    assert withheld["key_withheld"] is True and withheld["key_shredded"] is False
    assert withheld["failed"] == [] and [r["session_id"] for r in withheld["retained"]] == [
        session_id
    ]
    assert not container.keys.is_shredded(ACME)

    # Vencido el plazo desde el fin de la relación, repetir la baja destruye la clave.
    current = container.sessions.get(ACME, SessionId(session_id))
    container.sessions.save(
        replace(
            current,
            attributes={**current.attributes, "relationship_ended_at": utc_now().isoformat()},
            version=current.version + 1,
        ),
        expected_version=current.version,
    )
    later = utc_now() + timedelta(days=4_000)
    monkeypatch.setattr(purge_tenant_data, "utc_now", lambda: later)
    assert gcp.purge_job({"tenant_id": "acme", "shred_tenant_key": True})["key_shredded"]
    assert container.keys.is_shredded(ACME)
    versions = cloud.kms.versions[f"{RING}/cryptoKeys/tenant-acme"]
    assert [v.state for v in versions] == [State.DESTROY_SCHEDULED]
    assert not container.keys.is_shredded(GLOBEX)


def test_the_batch_jobs_purge_an_abandoned_session(
    cloud: _Cloud, flow_spec_document: dict[str, Any]
) -> None:
    _seed(flow_spec_document)
    container = build_container()
    gcp.reset_container(container)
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

    assert gcp.expire_sessions_job()["results"][0]["expired_count"] == 0
    assert gcp.purge_job({"tenant_id": "acme", "session_id": session_id.value})["failed"] == []

    assert container.sessions.get(ACME, session_id).state is SessionState.PURGED
    # Solo quedan las marcas vacías que sellan las direcciones de subida.
    assert set(cloud.gcs.bucket("docs").objects.values()) == {b""}
    assert gcp.retention_sweep_job()["results"][0]["failed"] == []
