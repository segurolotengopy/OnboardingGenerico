"""Matriz de aceptación de aislamiento A-01 a A-18 (`docs/05` §8.1).

`EVIDENCE` ata cada código del documento a pruebas concretas; las de este archivo cubren lo
que faltaba y se puede demostrar sin nube. Todos los datos son ficticios.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import dataclasses
import enum
import hashlib
import importlib
import inspect
import io
import json
import logging
import pkgutil
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from gcp_identity_support import StubVerifier
from offboarding_support import requested_long_ago, suspend

from onboarding_generico import application
from onboarding_generico.adapters import aead
from onboarding_generico.adapters.aead import TenantKey
from onboarding_generico.application import (
    PurgeCommand,
    PurgeTenantData,
    ResolveCaseCommand,
    ResolveDecision,
    ResolveDecisionCommand,
    StartLiveness,
    StartLivenessCommand,
    StartSession,
    StartSessionCommand,
    SubmitDocument,
    SubmitDocumentCommand,
    SubmitSelfie,
    SubmitSelfieCommand,
)
from onboarding_generico.application.handle_manual_review import (
    AssignCaseCommand,
    HandleManualReview,
)
from onboarding_generico.application.request_upload import (
    RequestUploadCommand,
    RequestUploadTarget,
)
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.crypto.envelope import (
    EnvelopeCipher,
    EnvelopeFieldCipher,
    LocalKeyProvider,
)
from onboarding_generico.domain.value_objects import SessionId, TenantId, utc_now
from onboarding_generico.errors import (
    DecryptionError,
    DomainError,
    KeyDestroyedError,
    OnboardingError,
    SessionNotFoundError,
    ValidationError,
)
from onboarding_generico.handlers.aws import lambda_handlers as aws
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.handlers.gcp import jobs as gcp_jobs
from onboarding_generico.observability import configure_logging, correlation_scope, get_logger

ROOT = Path(__file__).resolve().parents[2]
PRINCIPAL = "svc-requester"
VERIFIER = StubVerifier()
# Firman tokens de verdad. Se cargan así para que `mypy` no arrastre esos módulos.
_AWS_TOKENS = importlib.import_module("test_aws_identity")
_GCP_TOKENS = importlib.import_module("test_gcp_identity")

_THIS = "tests/unit/test_isolation_acceptance.py"
_AWS_KEYS = "tests/unit/test_aws_field_crypto.py"
_GCP_KEYS = "tests/unit/test_gcp_field_crypto.py"

#: Código de la matriz → pruebas que lo demuestran. Los que requieren nube no figuran.
EVIDENCE: dict[str, tuple[str, ...]] = {
    "A-05": (
        f"{_AWS_KEYS}::test_wrapped_data_keys_round_trip_and_are_tenant_bound",
        f"{_GCP_KEYS}::test_field_cipher_round_trip_and_bindings",
        "tests/unit/test_aead.py::test_another_tenant_or_another_record_fails",
        f"{_THIS}::test_the_aad_alone_binds_the_reference_cipher",
        f"{_THIS}::test_the_aad_alone_binds_the_aead_cipher",
        f"{_AWS_KEYS}::test_the_aad_alone_binds_data_to_its_tenant",
        f"{_AWS_KEYS}::test_the_encryption_context_alone_binds_the_branch_key",
        f"{_GCP_KEYS}::test_the_aad_alone_binds_data_to_its_tenant",
        f"{_GCP_KEYS}::test_the_kms_aad_alone_binds_the_branch_key",
    ),
    "A-06": (
        "tests/unit/test_crypto.py::test_decrypting_with_another_tenant_fails",
        "tests/unit/test_crypto.py::test_decrypt_item_with_wrong_tenant_fails",
        f"{_GCP_KEYS}::test_a_wrapped_key_copied_to_another_tenant_does_not_open",
    ),
    "A-07": (
        f"{_THIS}::test_another_tenants_session_is_indistinguishable_from_a_missing_one",
        "tests/unit/test_application.py::test_a_session_is_not_visible_from_another_tenant",
        "tests/unit/test_handlers_liveness.py::test_session_of_another_tenant_is_rejected",
        "tests/unit/test_aws_session_repository.py::test_find_get_roundtrip_and_tenant_scope",
        "tests/unit/test_gcp_persistence.py::test_tenant_isolation",
    ),
    "A-08": (
        f"{_THIS}::test_gcp_without_identity_creates_nothing",
        f"{_THIS}::test_gcp_rejects_a_token_and_creates_nothing",
        f"{_THIS}::test_aws_denies_a_token_and_creates_nothing",
        "tests/unit/test_handlers_identity.py::test_aws_without_authorizer_identity_is_a_401",
        "tests/unit/test_aws_identity.py::test_a_bad_token_is_rejected_without_leaking_it",
    ),
    "A-09": (
        f"{_THIS}::test_gcp_rejects_a_token_and_creates_nothing",
        f"{_THIS}::test_aws_denies_a_token_and_creates_nothing",
        "tests/unit/test_gcp_identity.py::test_wrong_claims_are_rejected",
        "tests/unit/test_aws_identity.py::test_a_bad_token_is_rejected_without_leaking_it",
    ),
    "A-11": (
        f"{_THIS}::test_only_adapters_import_cloud_sdks",
        "tests/contract/test_port_conformance.py::test_the_core_does_not_import_adapters",
    ),
    "A-12": (f"{_THIS}::test_every_use_case_requires_a_tenant_id",),
    "A-13": (
        f"{_THIS}::test_concurrent_aws_requests_never_cross_tenants",
        f"{_THIS}::test_concurrent_gcp_requests_never_cross_tenants",
        f"{_THIS}::test_concurrent_encryption_never_crosses_tenants",
        "tests/unit/test_platform.py::test_correlation_context_is_thread_local",
    ),
    "A-15": (
        f"{_THIS}::test_the_beacon_digest_differs_between_tenants",
        f"{_AWS_KEYS}::test_the_beacon_digest_differs_between_tenants",
        f"{_GCP_KEYS}::test_the_beacon_digest_differs_between_tenants",
        "tests/unit/test_crypto.py::test_beacon_is_deterministic_and_tenant_scoped",
    ),
    "A-16": (
        f"{_THIS}::test_offboarding_one_tenant_leaves_the_other_readable",
        f"{_AWS_KEYS}::test_destroying_one_tenant_key_leaves_the_other_readable",
        f"{_GCP_KEYS}::test_destroying_one_tenant_key_leaves_the_other_readable",
        "tests/unit/test_application.py::test_purge_with_shredding_destroys_the_tenant_key",
    ),
    "A-17": (
        f"{_THIS}::test_the_api_rejects_hostile_tenant_ids",
        f"{_THIS}::test_the_jobs_reject_hostile_tenant_ids",
        f"{_THIS}::test_neighbouring_tenant_ids_reach_nothing_of_acme",
        "tests/unit/test_value_objects.py::test_tenant_id_rejects_line_breaks",
    ),
    "A-18": (
        f"{_THIS}::test_a_full_flow_of_two_tenants_leaks_nothing_to_telemetry",
        "tests/unit/test_platform.py::test_logger_never_leaks_pii_even_in_the_message_fields",
        "tests/unit/test_relationship_end_api.py::test_the_subject_never_reaches_logs_metrics_or_traces",
    ),
}


# --------------------------------------------------------------------------
# El documento y la evidencia
# --------------------------------------------------------------------------


def _functions_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def test_every_code_has_evidence_or_needs_cloud() -> None:
    document = (ROOT / "docs" / "05-multitenancy-y-aislamiento.md").read_text(encoding="utf-8")
    rows: dict[str, str] = {}
    for line in document.splitlines():
        found = re.match(r"^\| \*\*(A-\d\d)\*\* \|", line)
        if found:
            assert found[1] not in rows, f"{found[1]} está repetido"
            rows[found[1]] = line.strip().strip("|").split("|")[-1].strip()
    assert sorted(rows) == [f"A-{n:02d}" for n in range(1, 19)]
    assert set(EVIDENCE) <= set(rows)

    for code, status in rows.items():
        # Después de «Requiere nube» puede ir una nota.
        if re.fullmatch(r"Requiere nube(;.+)?", status):
            assert code not in EVIDENCE, f"{code} requiere nube y no lleva pruebas"
            continue
        assert re.fullmatch(r"CI|CI parcial: .+", status), f"{code}: estado desconocido"
        assert EVIDENCE.get(code), f"{code} no tiene ninguna prueba"
        for reference in EVIDENCE[code]:
            path, name = reference.split("::")
            assert name in _functions_of(ROOT / path), f"{code}: no existe {reference}"


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _inject_container(container: Container) -> Iterator[None]:
    aws.reset_container(container)
    gcp.reset_container(container)
    gcp.reset_token_verifier(VERIFIER)  # type: ignore[arg-type]
    yield
    aws.reset_token_verifier(None)
    gcp.reset_token_verifier(None)
    aws.reset_container(None)
    gcp.reset_container(None)


@pytest.fixture()
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(level="DEBUG", stream=stream)
    yield stream
    configure_logging(level="CRITICAL")


def _aws_event(
    path: str,
    tenant: str,
    principal: str,
    body: dict[str, Any] | None = None,
    correlation_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    event: dict[str, Any] = {
        "httpMethod": "POST",
        "path": path,
        "body": json.dumps(body or {}),
        "requestContext": {"authorizer": {"tenant_id": tenant, "principal": principal}},
    }
    if correlation_id:
        event["headers"] = {"x-correlation-id": correlation_id}
    response = aws.api_sessions(event, None)
    raw = response["body"]
    return int(response["statusCode"]), json.loads(raw) if raw else {}


async def _asgi(
    app: Any, path: str, body: dict[str, Any], headers: Mapping[str, str]
) -> tuple[int, dict[str, Any]]:
    payload = json.dumps(body).encode()
    raw_headers = [(b"content-type", b"application/json")] + [
        (k.encode(), v.encode()) for k, v in headers.items()
    ]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if delivered:
            await asyncio.Event().wait()  # el cliente no se desconecta
        delivered = True
        await asyncio.sleep(0)  # cede el turno: las peticiones concurrentes se intercalan
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return int(status), json.loads(raw) if raw else {}


def _new_session(
    container: Container,
    tenant: TenantId,
    subject: str = "subj-1",
    principal: str = PRINCIPAL,
) -> str:
    return (
        StartSession(container)
        .execute(
            StartSessionCommand(
                tenant_id=tenant.value,
                subject_ref=subject,
                country="MX",
                document_type="INE_2019",
                principal=principal,
            )
        )
        .session_id
    )


def _snapshot(container: Container, tenant: TenantId, session_id: str) -> tuple[Any, ...]:
    return (
        container.sessions.get(tenant, SessionId(session_id)),
        tuple(container.sessions.audit_trail(tenant, SessionId(session_id))),
        container.storage.object_count(tenant),  # type: ignore[attr-defined]
    )


def _assert_nothing_was_created(container: Container) -> None:
    sessions: Any = container.sessions
    assert sessions._sessions == {} and sessions._audit == {}
    storage: Any = container.storage
    assert storage._objects == {} and storage._presigned == {}


# --------------------------------------------------------------------------
# A-05: con la misma clave para todos, solo los datos asociados separan
# --------------------------------------------------------------------------


class _OneKeyForAll:
    """Fuente de claves que entrega el mismo material a cualquier comercio."""

    def current_key(self, tenant_id: TenantId) -> TenantKey:
        return TenantKey(1, b"k" * 32)

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
        return TenantKey(version, b"k" * 32)

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        return b"d" * length

    def data_key_for(self, tenant_id: TenantId, *, purpose: str = "field") -> tuple[bytes, bytes]:
        return b"k" * 32, b"envuelta"

    def unwrap(self, tenant_id: TenantId, wrapped_key: bytes, *, purpose: str = "field") -> bytes:
        return b"k" * 32


def test_the_aad_alone_binds_the_reference_cipher(
    tenant: TenantId, other_tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys: Any = _OneKeyForAll()
    envelopes = EnvelopeCipher(keys)
    envelope = envelopes.encrypt(tenant, b"dato")
    assert envelopes.decrypt(tenant, envelope) == b"dato"
    with pytest.raises(DecryptionError):
        envelopes.decrypt(other_tenant, envelope)

    records = EnvelopeFieldCipher(envelopes, keys)
    record = records.encrypt_item(tenant, {"id_number": "1"}, record_id="s")
    with pytest.raises(DecryptionError, match="firma"):
        records.decrypt_item(other_tenant, record, record_id="s")
    # Con la firma rehecha para el otro comercio, todavía lo detiene el sobre del campo.
    body = {k: v for k, v in record.items() if k != records.SIGNATURE_FIELD}
    forged = {**body, records.SIGNATURE_FIELD: records._sign(other_tenant, body, "s")}
    with pytest.raises(DecryptionError, match="sobre"):
        records.decrypt_item(other_tenant, forged, record_id="s")

    # La clave envuelta, con la misma clave de comercio para los dos.
    monkeypatch.setattr(LocalKeyProvider, "_tenant_key", lambda *_: b"t" * 32)
    local = LocalKeyProvider()
    plaintext, wrapped = local.data_key_for(tenant)
    assert local.unwrap(tenant, wrapped) == plaintext
    with pytest.raises(DecryptionError):
        local.unwrap(other_tenant, wrapped)


def test_the_aad_alone_binds_the_aead_cipher(
    tenant: TenantId, other_tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(aead, "key_info", lambda *a, **k: b"la-misma-derivacion")
    keys = _OneKeyForAll()
    cipher = aead.AesGcmFieldCipher(keys)
    record = cipher.encrypt_item(tenant, {"id_number": "1"}, record_id="s")
    assert cipher.decrypt_item(tenant, record, record_id="s") == {"id_number": "1"}
    with pytest.raises(DecryptionError, match="firma"):
        cipher.decrypt_item(other_tenant, record, record_id="s")
    body = {k: v for k, v in record.items() if k != aead.SIGNATURE_FIELD}
    salt = base64.b64decode(body[aead.META_FIELD]["salt"])
    key = keys.current_key(other_tenant)
    forged = {**body, aead.SIGNATURE_FIELD: cipher._sign(other_tenant, key, salt, "s", body)}
    with pytest.raises(DecryptionError, match="campo"):
        cipher.decrypt_item(other_tenant, forged, record_id="s")


def test_the_beacon_digest_differs_between_tenants(
    tenant: TenantId, other_tenant: TenantId
) -> None:
    """Sin el prefijo del comercio: una clave de índice común daría la misma huella."""
    keys = LocalKeyProvider()
    cipher = EnvelopeFieldCipher(EnvelopeCipher(keys), keys)
    own, foreign = (
        cipher.beacon(current, "email", "persona@example.com").partition("#")[2]
        for current in (tenant, other_tenant)
    )
    assert own and foreign and own != foreign


# --------------------------------------------------------------------------
# A-07: la sesión ajena no se distingue de la inexistente
# --------------------------------------------------------------------------

_MISSING_SESSION = "0" * 32


def _session_operations(c: Container) -> dict[str, Callable[[str], Any]]:
    """Cada comando de `globex` que recibe un identificador de sesión."""
    who: dict[str, Any] = {"tenant_id": "globex", "principal": PRINCIPAL}
    return {
        "uploads": lambda sid: RequestUploadTarget(c).execute(
            RequestUploadCommand(session_id=sid, slot="DOC_FRONT", **who)
        ),
        "artifacts": lambda sid: SubmitDocument(c).execute(
            SubmitDocumentCommand(
                session_id=sid,
                slot="DOC_FRONT",
                object_key=f"sessions/{sid}/DOC_FRONT",
                sha256="0" * 64,
                **who,
            )
        ),
        "liveness": lambda sid: StartLiveness(c).execute(
            StartLivenessCommand(session_id=sid, **who)
        ),
        "selfie": lambda sid: SubmitSelfie(c).execute(
            SubmitSelfieCommand(
                session_id=sid,
                object_key=f"sessions/{sid}/SELFIE",
                sha256="0" * 64,
                liveness_session_id="x",
                **who,
            )
        ),
        "decision": lambda sid: ResolveDecision(c).execute(
            ResolveDecisionCommand(session_id=sid, **who)
        ),
        "purge": lambda sid: PurgeTenantData(c).execute(PurgeCommand(session_id=sid, **who)),
    }


def _error_of(operation: Callable[[str], Any], identifier: str) -> tuple[type, str]:
    with pytest.raises(OnboardingError) as failure:
        operation(identifier)
    text = json.dumps(failure.value.to_dict(), sort_keys=True, default=str)
    return type(failure.value), text.replace(identifier, "<id>")


def test_another_tenants_session_is_indistinguishable_from_a_missing_one(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    session_id = _new_session(container, tenant)
    case = container.human_review.open_case(tenant, SessionId(session_id), reasons=["revisar"])
    before = _snapshot(container, tenant, session_id)

    expected = {"purge": ValidationError}
    for name, operation in _session_operations(container).items():
        foreign = _error_of(operation, session_id)
        assert foreign == _error_of(operation, _MISSING_SESSION), name
        assert foreign[0] is expected.get(name, SessionNotFoundError), name

    def resolve(case_id: str) -> Any:
        return HandleManualReview(container).resolve(
            ResolveCaseCommand(
                tenant_id="globex",
                case_id=case_id,
                reviewer=PRINCIPAL,
                outcome="APPROVED",
                principal=PRINCIPAL,
            )
        )

    foreign = _error_of(resolve, case.case_id)
    assert foreign == _error_of(resolve, "rev-acme-999")
    assert foreign[0] is DomainError
    assign = AssignCaseCommand(tenant_id="globex", reviewer=PRINCIPAL, principal=PRINCIPAL)
    assert HandleManualReview(container).assign_next(assign) is None

    assert _snapshot(container, tenant, session_id) == before
    still_open = container.human_review.get_case(tenant, case.case_id)
    assert still_open is not None and still_open.state == "PENDING_REVIEW"


# --------------------------------------------------------------------------
# A-08 y A-09: sin identidad válida no se crea nada
# --------------------------------------------------------------------------

_CREATE_BODY = {"subject_ref": "subj-x", "country": "MX", "document_type": "INE_2019"}


@pytest.mark.parametrize("headers", [{}, {"authorization": "Bearer token-desconocido"}])
def test_gcp_without_identity_creates_nothing(
    headers: dict[str, str], container: Container, tenant: TenantId
) -> None:
    body = {**_CREATE_BODY, "tenant_id": tenant.value, "principal": PRINCIPAL}
    status, payload = asyncio.run(_asgi(gcp.create_app(), "/v1/sessions", body, headers))
    assert status == 401
    assert payload["error"]["code"] == "OG_UNAUTHORIZED"
    _assert_nothing_was_created(container)


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://emisor.example.com"},
        {"aud": "otro-servicio"},
        {"sub": "sujeto-sin-comercio"},
    ],
    ids=["issuer", "audience", "no-tenant"],
)
def test_gcp_rejects_a_token_and_creates_nothing(
    overrides: dict[str, str], container: Container
) -> None:
    """Token firmado y vigente, verificado por el verificador real de Google."""
    gcp.reset_token_verifier(_GCP_TOKENS._verifier())
    headers = {"authorization": f"Bearer {_GCP_TOKENS._token(**overrides)}"}
    status, payload = asyncio.run(_asgi(gcp.create_app(), "/v1/sessions", _CREATE_BODY, headers))
    assert status == 401
    assert payload["error"]["code"] == "OG_UNAUTHORIZED"
    _assert_nothing_was_created(container)


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://emisor.example.com"},
        {"client_id": "otro-cliente"},
        {"tenant_id": None},
    ],
    ids=["issuer", "client", "no-tenant"],
)
def test_aws_denies_a_token_and_creates_nothing(
    overrides: dict[str, str | None], container: Container
) -> None:
    """El autorizador deniega: la pasarela no llega a invocar el manejador."""
    verifier = _AWS_TOKENS._verifier(allowed_client_ids=(_AWS_TOKENS.CLIENT,))
    aws.reset_token_verifier(verifier)
    token = _AWS_TOKENS._token(**overrides)
    response = _AWS_TOKENS._authorize({"Authorization": f"Bearer {token}"})
    assert response["policyDocument"]["Statement"][0]["Effect"] == "Deny"
    # «anonymous»: la negativa es del token, no de un permiso que falte.
    assert response["principalId"] == "anonymous"
    assert response["context"] == {}
    # Aun si la pasarela invocara el manejador con ese contexto, no se crearía nada.
    event = {
        "httpMethod": "POST",
        "path": "/v1/sessions",
        "body": json.dumps(_CREATE_BODY),
        "requestContext": {"authorizer": response["context"]},
    }
    assert aws.api_sessions(event, None)["statusCode"] == 401
    _assert_nothing_was_created(container)


# --------------------------------------------------------------------------
# A-11 y A-12: arquitectura
# --------------------------------------------------------------------------


def test_only_adapters_import_cloud_sdks() -> None:
    package = ROOT / "src" / "onboarding_generico"
    forbidden = {"boto3", "botocore", "google"}
    offending: list[str] = []
    scanned = 0
    for path in package.rglob("*.py"):
        if path.relative_to(package).parts[0] == "adapters":
            continue
        scanned += 1
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            line = getattr(node, "lineno", 0)
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module or ""]
            elif isinstance(node, ast.Call):
                called = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if called in {"import_module", "__import__"}:
                    offending.append(f"{path.name}:{line} importación dinámica")
            offending += [f"{path.name}:{line} {n}" for n in names if n.split(".")[0] in forbidden]
    assert scanned > 20
    assert offending == []


#: Puntos de entrada de `application/` sin `tenant_id` propio, con su motivo.
_WITHOUT_TENANT: dict[str, str] = {
    "provision_tenant.PlanGlobalPublication.execute": "publica una especificación GLOBAL",
    "provision_tenant.ApplyProvisioningPlan.execute": "el comercio va en cada cambio del plan",
    "expire_stale_sessions.expire_tenants": "recorre varios y delega en un comando con tenant_id",
}


def _requires_tenant(module: Any, function: Any) -> bool:
    parameters = inspect.signature(function).parameters
    if "tenant_id" in parameters:
        return parameters["tenant_id"].default is inspect.Parameter.empty
    command = parameters.get("command")
    if command is None:
        return False
    declared = getattr(module, str(command.annotation), None)
    if declared is None or not dataclasses.is_dataclass(declared):
        return False
    return any(
        f.name == "tenant_id"
        and f.default is dataclasses.MISSING
        and f.default_factory is dataclasses.MISSING
        for f in dataclasses.fields(declared)
    )


def _entry_points() -> Iterator[tuple[str, bool]]:
    """`(nombre, exige tenant_id)` de cada caso de uso y función que recibe el contenedor."""
    for info in pkgutil.iter_modules(application.__path__):
        module = importlib.import_module(f"{application.__name__}.{info.name}")
        for name, member in vars(module).items():
            if name.startswith("_") or getattr(member, "__module__", None) != module.__name__:
                continue
            if inspect.isfunction(member):
                if "container" in inspect.signature(member).parameters:
                    yield f"{info.name}.{name}", _requires_tenant(module, member)
            elif inspect.isclass(member):
                if dataclasses.is_dataclass(member) or issubclass(
                    member, enum.Enum | BaseException
                ):
                    continue
                built_for_tenant = _requires_tenant(module, member.__init__)
                for method, value in vars(member).items():
                    function = getattr(value, "__func__", value)
                    if not method.startswith("_") and inspect.isfunction(function):
                        yield (
                            f"{info.name}.{name}.{method}",
                            built_for_tenant or _requires_tenant(module, function),
                        )


def test_every_use_case_requires_a_tenant_id() -> None:
    found = dict(_entry_points())
    assert {
        "start_session.StartSession.execute",
        "submit_selfie.SubmitSelfie.execute",
        "purge_tenant_data.PurgeTenantData.execute",
        "handle_manual_review.HandleManualReview.resolve",
        "request_upload.issue_upload",
    } <= set(found)
    assert {name for name, requires in found.items() if not requires} == set(_WITHOUT_TENANT)


# --------------------------------------------------------------------------
# A-13: concurrencia
# --------------------------------------------------------------------------

_SHOPS = tuple(f"shop-{n:02d}" for n in range(20))
_SHOP_RE = re.compile(r"shop-\d\d")
_REQUESTS = 200


@pytest.fixture()
def shops(container: Container) -> Container:
    for shop in _SHOPS:
        provision_demo_tenant(container, TenantId(shop), principal=f"svc-{shop}")
    return container


@contextlib.contextmanager
def _frequent_switches() -> Iterator[None]:
    previous = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        yield
    finally:
        sys.setswitchinterval(previous)


def _request(index: int) -> tuple[str, str, dict[str, Any]]:
    """Comercio, identificador de correlación y cuerpo de la petición `index`."""
    shop = _SHOPS[index % len(_SHOPS)]
    body = {
        "subject_ref": f"subject-{shop}-{index}",
        "external_ref": f"external-{shop}-{index}",
        "country": "MX",
        "document_type": "INE_2019",
    }
    return shop, f"{shop}.request-{index}", body


def _assert_log_belongs_to_its_request(output: str) -> None:
    expected = {_request(index)[1] for index in range(_REQUESTS)}
    seen: set[str] = set()
    for line in output.splitlines():
        record = json.loads(line)
        correlation_id = record["correlation_id"]
        assert correlation_id in expected, line
        shop = correlation_id.split(".")[0]
        assert record["tenant_id"] == shop, line
        assert set(_SHOP_RE.findall(line)) == {shop}, line
        seen.add(correlation_id)
    assert seen == expected


def _assert_sessions_do_not_cross(
    container: Container, results: list[tuple[int, dict[str, Any]]]
) -> None:
    assert len(results) == _REQUESTS
    for index, (status, payload) in enumerate(results):
        shop, _, body = _request(index)
        assert status == 201, payload
        assert set(_SHOP_RE.findall(json.dumps(payload))) == {shop}
        urls = [target["url"] for target in payload["upload_targets"]]
        assert urls and all(f"/tenants/{shop}/" in url for url in urls)
        tenant_id = TenantId(shop)
        session_id = SessionId(payload["session_id"])
        session = container.sessions.get(tenant_id, session_id)
        assert session.subject.value == body["subject_ref"]
        assert session.external_ref == body["external_ref"]
        trail = container.sessions.audit_trail(tenant_id, session_id)
        assert trail and all(e.tenant_id == shop and e.actor == f"svc-{shop}" for e in trail)
    assert len({payload["session_id"] for _, payload in results}) == _REQUESTS


@pytest.mark.slow
def test_concurrent_aws_requests_never_cross_tenants(shops: Container, log: io.StringIO) -> None:
    def create(index: int) -> tuple[int, dict[str, Any]]:
        shop, correlation_id, body = _request(index)
        return _aws_event("/v1/sessions", shop, f"svc-{shop}", body, correlation_id)

    with _frequent_switches(), ThreadPoolExecutor(20) as pool:
        results = list(pool.map(create, range(_REQUESTS)))

    _assert_sessions_do_not_cross(shops, results)
    _assert_log_belongs_to_its_request(log.getvalue())


@pytest.mark.slow
def test_concurrent_gcp_requests_never_cross_tenants(shops: Container, log: io.StringIO) -> None:
    app = gcp.create_app()
    headers = []
    for index in range(_REQUESTS):
        shop, correlation_id, _ = _request(index)
        headers.append(
            {
                "authorization": f"Bearer {VERIFIER.issue(shop, f'svc-{shop}')}",
                "x-correlation-id": correlation_id,
            }
        )

    async def run() -> list[tuple[int, dict[str, Any]]]:
        return await asyncio.gather(
            *(_asgi(app, "/v1/sessions", _request(i)[2], headers[i]) for i in range(_REQUESTS))
        )

    results = asyncio.run(run())

    _assert_sessions_do_not_cross(shops, results)
    _assert_log_belongs_to_its_request(log.getvalue())


@pytest.mark.slow
def test_concurrent_encryption_never_crosses_tenants(shops: Container, log: io.StringIO) -> None:
    logger = get_logger("acceptance")

    def cycle(index: int) -> None:
        shop, correlation_id, _ = _request(index)
        tenant_id = TenantId(shop)
        item = {"id_number": f"NUMBER-{shop}-{index}"}
        with correlation_scope(correlation_id=correlation_id, tenant_id=shop):
            encrypted = shops.cipher.encrypt_item(tenant_id, item)
            ref = shops.storage.put(tenant_id, f"cycles/{index}", item["id_number"].encode())
            assert shops.cipher.decrypt_item(tenant_id, encrypted) == item
            assert shops.storage.get(tenant_id, ref) == item["id_number"].encode()
            assert ref.key.startswith(f"tenants/{shop}/")
            with pytest.raises(DecryptionError):
                shops.cipher.decrypt_item(TenantId(_request(index + 1)[0]), encrypted)
            logger.info("ciclo completado", object_key=ref.key)

    with _frequent_switches(), ThreadPoolExecutor(20) as pool:
        list(pool.map(cycle, range(_REQUESTS)))

    # Solo las líneas propias: el descifrado ajeno deja además una señal de seguridad.
    own = [
        line
        for line in log.getvalue().splitlines()
        if json.loads(line)["logger"].endswith(".acceptance")
    ]
    _assert_log_belongs_to_its_request("\n".join(own))


# --------------------------------------------------------------------------
# A-16: la baja de un comercio no alcanza a otro
# --------------------------------------------------------------------------


def test_offboarding_one_tenant_leaves_the_other_readable(
    container: Container, tenant: TenantId, other_tenant: TenantId
) -> None:
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    kept: dict[str, tuple[Any, Any, str]] = {}
    for current in (tenant, other_tenant):
        item = {"id_number": f"NUMBER-{current.value}"}
        encrypted = container.cipher.encrypt_item(current, item)
        ref = container.storage.put(current, "records/one", current.value.encode())
        kept[current.value] = (encrypted, ref, _new_session(container, current))
    survivor = _snapshot(container, other_tenant, kept["globex"][2])

    suspend(container, tenant)
    requested_long_ago(container, tenant)
    result = PurgeTenantData(container).execute(
        PurgeCommand(tenant_id=tenant.value, principal=PRINCIPAL, shred_tenant_key=True)
    )

    assert result.key_shredded is True
    with pytest.raises(KeyDestroyedError):
        container.cipher.decrypt_item(tenant, kept["acme"][0])
    encrypted, ref, session_id = kept["globex"]
    assert container.cipher.decrypt_item(other_tenant, encrypted) == {"id_number": "NUMBER-globex"}
    assert container.storage.get(other_tenant, ref) == b"globex"
    assert _snapshot(container, other_tenant, session_id) == survivor


# --------------------------------------------------------------------------
# A-17: identificadores hostiles y vecinos
# --------------------------------------------------------------------------

_FRAGMENTS: tuple[str, ...] = (
    "#",
    "TENANT#",
    "../",
    "..",
    ".",
    "/",
    "\\",
    "%",
    "%2F",
    "*",
    "?",
    " ",
    "\t",
    "\n",
    "\r\n",
    "\x00",
    "_",
    "A",
    "'",
    '"',
    ";",
    "|",
    "&",
    "$",
    "{",
    "}",
    " OR 1=1",
    "\u0430",  # «a» cirílica
    "\u0435",  # «e» cirílica
    "\uff41",  # «a» de ancho completo
    "\uff0f",  # barra de ancho completo
    "\u00e9",
    "\u200b",
    "\u202e",
    "\ufeff",
)

#: Cada fragmento en cada posición de un identificador válido.
_HOSTILE: tuple[str, ...] = tuple(
    dict.fromkeys(
        "acme"[:position] + fragment + "acme"[position:]
        for fragment in _FRAGMENTS
        for position in range(len("acme") + 1)
    )
)


def test_the_api_rejects_hostile_tenant_ids(container: Container, tenant: TenantId) -> None:
    session_id = _new_session(container, tenant)
    before = _snapshot(container, tenant, session_id)
    base = f"/v1/sessions/{session_id}"
    artifact = {"slot": "DOC_FRONT", "object_key": "k", "sha256": "0" * 64}
    routes: dict[str, dict[str, Any]] = {
        "/v1/sessions": _CREATE_BODY,
        f"{base}/uploads": {"slot": "DOC_FRONT"},
        f"{base}/artifacts": artifact,
        f"{base}/liveness": {},
        f"{base}/selfie": {**artifact, "liveness_session_id": "x"},
        f"{base}/decision": {},
        "/v1/reviews:next": {},
        "/v1/reviews:resolve": {"case_id": "rev-acme-1", "outcome": "APPROVED"},
        "/v1/subjects:relationship-ended": {
            "subject_ref": "subj-1",
            "ended_at": "2026-01-01T00:00:00+00:00",
        },
    }
    for hostile in _HOSTILE:
        for path, body in routes.items():
            status, payload = _aws_event(path, hostile, PRINCIPAL, body)
            assert (status, payload["error"]["code"]) == (400, "OG_VALIDATION"), (hostile, path)
    assert _snapshot(container, tenant, session_id) == before
    sessions: Any = container.sessions
    assert list(sessions._sessions) == [("acme", session_id)]


def test_the_jobs_reject_hostile_tenant_ids(
    container: Container, tenant: TenantId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    session_id = _new_session(container, tenant)
    before = _snapshot(container, tenant, session_id)
    for hostile in _HOSTILE:
        direct: dict[str, Any] = {"tenant_id": hostile, "session_id": session_id}
        jobs: tuple[Callable[[], Any], ...] = (
            lambda: aws.gdpr_purge({"tenant_id": hostile}, None),  # noqa: B023
            lambda: aws.gdpr_purge(direct, None),  # noqa: B023
            lambda: gcp.purge_job({"tenant_id": hostile}),  # noqa: B023
            lambda: aws.expire_sessions({"tenant_id": hostile}, None),  # noqa: B023
            lambda: gcp.expire_sessions_job({"tenant_id": hostile}),  # noqa: B023
        )
        for job in jobs:
            with pytest.raises(ValidationError):
                job()
        assert gcp_jobs.main(["purge", "--tenant-id", hostile]) == 1, repr(hostile)

        record = {
            "dynamodb": {
                "SequenceNumber": "1",
                "NewImage": {
                    "PK": {"S": f"TENANT#{hostile}"},
                    "entity_type": {"S": "ERASURE_REQUEST"},
                    "session_id": {"S": session_id},
                },
            }
        }
        batch = aws.gdpr_purge({"Records": [record]}, None)
        assert batch["batchItemFailures"] == [{"itemIdentifier": "1"}], repr(hostile)
        assert batch["failed"] == [{"item": "1", "code": "OG_VALIDATION"}], repr(hostile)
        assert batch["results"] == []
    assert _snapshot(container, tenant, session_id) == before


@pytest.mark.parametrize("neighbour", ["acm", "acmee", "globex"])
def test_neighbouring_tenant_ids_reach_nothing_of_acme(
    neighbour: str, container: Container, tenant: TenantId
) -> None:
    provision_demo_tenant(container, TenantId(neighbour), principal=PRINCIPAL)
    session_id = _new_session(container, tenant, "subj-of-acme")
    container.storage.put(tenant, f"sessions/{session_id}/DOC_FRONT", b"imagen")
    before = _snapshot(container, tenant, session_id)

    for suffix in ("uploads", "liveness", "decision"):
        status, payload = _aws_event(
            f"/v1/sessions/{session_id}/{suffix}", neighbour, PRINCIPAL, {"slot": "DOC_FRONT"}
        )
        assert (status, payload["error"]["code"]) == (404, "OG_SESSION_NOT_FOUND"), suffix
    status, payload = _aws_event(
        "/v1/subjects:relationship-ended",
        neighbour,
        PRINCIPAL,
        {"subject_ref": "subj-of-acme", "ended_at": "2026-01-01T00:00:00+00:00"},
    )
    assert (status, payload["error"]["code"]) == (404, "OG_SUBJECT_NOT_FOUND")
    purge = {"tenant_id": neighbour, "principal": PRINCIPAL}
    with pytest.raises(ValidationError):
        aws.gdpr_purge({**purge, "session_id": session_id}, None)
    assert aws.gdpr_purge(purge, None)["statusCode"] == 200
    assert container.storage.delete_prefix(TenantId(neighbour), "") == 0

    assert _snapshot(container, tenant, session_id) == before


# --------------------------------------------------------------------------
# A-18: telemetría
# --------------------------------------------------------------------------

_TD1 = (
    "I<UTOD231458907<<<<<<<<<<<<<<<\n7408122F1204159UTO<<<<<<<<<<<6\nERIKSSON<<ANNA<MARIA<<<<<<<<<<"
)
#: Datos ficticios del ejemplo canónico de ICAO 9303.
_CLAIMS = {
    "first_name": "ANNA MARIA",
    "last_name": "ERIKSSON",
    "id_number": "D23145890",
    "birth_date": "1974-08-12",
    "expiry_date": "2012-04-15",
    "issuing_state": "UTO",
    "nationality": "UTO",
    "sex": "F",
}


def _full_flow(container: Container, shop: str, subject: str, external: str) -> None:
    tenant_id = TenantId(shop)

    def call(path: str, body: dict[str, Any], expected: int) -> dict[str, Any]:
        status, payload = _aws_event(path, shop, PRINCIPAL, body)
        assert status == expected, (path, payload)
        return payload

    def upload(key: str, data: bytes) -> tuple[Any, dict[str, Any]]:
        ref = container.storage.put(tenant_id, key, data, content_type="image/jpeg")
        digest = hashlib.sha256(data).hexdigest()
        return ref, {"object_key": key, "sha256": digest, "size_bytes": len(data)}

    created = call(
        "/v1/sessions",
        {**_CREATE_BODY, "subject_ref": subject, "external_ref": external},
        201,
    )
    base = f"/v1/sessions/{created['session_id']}"
    prefix = f"sessions/{created['session_id']}"

    ref, document = upload(f"{prefix}/DOC_FRONT", f"front-{shop}".encode())
    fields = ("id_number", "first_name", "last_name", "birth_date", "expiry_date")
    ocr: Any = container.ocr
    ocr.script(ref, "\n".join(_CLAIMS[name] for name in fields))
    mrz: Any = container.mrz
    mrz.script(ref, _TD1)
    llm: Any = container.llm
    llm.script("MX/INE_2019", dict(_CLAIMS))
    call(f"{base}/artifacts", {"slot": "DOC_FRONT", **document}, 200)

    ticket = call(f"{base}/liveness", {}, 201)
    selfie_ref, selfie = upload(f"{prefix}/SELFIE", f"selfie-{shop}".encode())
    liveness_id = ticket["liveness_session_id"]
    liveness: Any = container.liveness
    liveness.script(liveness_id, score=0.96, audited_image=selfie_ref)
    stored = container.sessions.get(tenant_id, SessionId(created["session_id"]))
    assert stored.document_image is not None
    face_match: Any = container.face_match
    face_match.script(selfie_ref, stored.document_image, 0.93)
    call(f"{base}/selfie", {**selfie, "liveness_session_id": liveness_id}, 200)
    call(f"{base}/decision", {}, 200)
    case = call("/v1/reviews:next", {}, 200)
    call("/v1/reviews:resolve", {"case_id": case["case_id"], "outcome": "REJECTED"}, 200)
    notice = {"subject_ref": subject, "ended_at": utc_now().isoformat()}
    call("/v1/subjects:relationship-ended", notice, 200)
    # Un rechazo que recibe el titular: tampoco debe repetirlo en el registro.
    call("/v1/subjects:relationship-ended", {**notice, "ended_at": subject}, 400)
    aws.gdpr_purge({"tenant_id": shop, "principal": PRINCIPAL}, None)


def test_a_full_flow_of_two_tenants_leaks_nothing_to_telemetry(
    container: Container,
    tenant: TenantId,
    other_tenant: TenantId,
    log: io.StringIO,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    provision_demo_tenant(container, other_tenant, principal=PRINCIPAL)
    private = {
        tenant.value: ("titular-ficticio-uno", "referencia-externa-uno"),
        other_tenant.value: ("titular-ficticio-dos", "referencia-externa-dos"),
    }
    # Un tramo de registro por comercio: nada de lo escrito mientras se atiende a uno puede
    # nombrar al otro, lleve o no `tenant_id` la línea.
    segments: dict[str, str] = {}
    for shop, (subject, external) in private.items():
        log.seek(0)
        log.truncate()
        _full_flow(container, shop, subject, external)
        segments[shop] = log.getvalue()

    telemetry: Any = container.telemetry
    metrics = repr(
        [getattr(telemetry, name) for name in type(telemetry).__slots__ if name != "_lock"]
    )
    assert "sessions_started" in metrics
    personal = [value for value in _CLAIMS.values() if len(value) > 3]
    personal += _TD1.split("\n") + [value for pair in private.values() for value in pair]
    for text in (*segments.values(), caplog.text, metrics):
        assert [value for value in personal if value in text] == []

    for shop, segment in segments.items():
        messages: set[str] = set()
        unattributed: set[str] = set()
        for line in segment.splitlines():
            assert [o for o in private if o != shop and re.search(rf"\b{o}\b", line)] == [], line
            record = json.loads(line)
            if record.get("tenant_id") is None:
                unattributed.add(record["message"])
            else:
                assert record["tenant_id"] == shop, line
                messages.add(record["message"])
        # La única sin `tenant_id` es el defecto que fija la prueba `xfail` de abajo.
        assert unattributed <= {"error de dominio"}, unattributed
        # Sin estas líneas el recorrido no habría llegado a los pasos que se quieren vigilar.
        assert {
            "sesión creada",
            "decisión emitida",
            "caso asignado",
            "fin de relación registrado",
        } <= messages, messages


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="`api_sessions` registra el error fuera del `correlation_scope`: la línea sale sin "
    "`tenant_id` y con correlación `unbound`",
)
def test_the_aws_error_line_carries_the_tenant(tenant: TenantId, log: io.StringIO) -> None:
    status, _ = _aws_event(
        "/v1/sessions/" + "0" * 32 + "/decision", tenant.value, PRINCIPAL, correlation_id="req-1"
    )
    assert status == 404
    (line,) = [
        record
        for record in map(json.loads, log.getvalue().splitlines())
        if record["message"] == "error de dominio"
    ]
    assert (line.get("tenant_id"), line["correlation_id"]) == (tenant.value, "req-1")
