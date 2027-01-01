"""Puntos de entrada de GCP: aplicación HTTP de Cloud Run y trabajo de purga.

Diferencia estructural con AWS, no cosmética: **GCP API Gateway solo admite
autenticación declarativa** (API keys, JWT contra emisores configurados,
cuentas de servicio) y no ejecuta código arbitrario por petición. No hay
equivalente del Lambda Authorizer, de modo que la autorización se aplica como
**middleware in-process** de esta aplicación. Eso resulta más portable, no
menos: saca la autorización del adaptador de infraestructura y la lleva al
núcleo.

También se pierde el caché de authorizer de API Gateway (hasta 3.600 s); se
sustituye por caché en proceso con TTL.

La identidad sale solo del token de identidad de Google del comercio, que el
middleware verifica de nuevo aunque el gateway ya lo haya validado. El gateway
reemplaza `Authorization` por su propio token y deja el del cliente en
`X-Forwarded-Authorization`
(https://docs.cloud.google.com/api-gateway/docs/oasv2-extensions), de modo que
esa cabecera tiene precedencia. Ninguna otra cabecera cuenta.

FastAPI se importa de forma diferida dentro de `create_app()`, para que este
módulo se pueda importar sin el extra `gcp` instalado.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ...adapters.gcp.identity import GoogleTokenVerifier
from ...adapters.oidc import AuthenticationError, VerifiedIdentity
from ...application.expire_stale_sessions import expire_tenants, sweep_tenants
from ...application.handle_manual_review import (
    AssignCaseCommand,
    HandleManualReview,
    ResolveCaseCommand,
)
from ...application.purge_tenant_data import PurgeCommand, PurgeTenantData
from ...application.record_relationship_end import (
    RecordRelationshipEnd,
    RecordRelationshipEndCommand,
)
from ...application.request_upload import RequestUploadCommand, RequestUploadTarget
from ...application.resolve_decision import ResolveDecision, ResolveDecisionCommand
from ...application.start_liveness import StartLiveness, StartLivenessCommand
from ...application.start_session import StartSession, StartSessionCommand
from ...application.submit_document import SubmitDocument, SubmitDocumentCommand
from ...application.submit_selfie import SubmitSelfie, SubmitSelfieCommand
from ...config import load_settings
from ...container import Container, build_container
from ...errors import (
    AuthorizationError,
    ConfigurationError,
    MissingDependencyError,
    OnboardingError,
    ValidationError,
)
from ...observability import (
    accepted_correlation_id,
    correlation_scope,
    get_logger,
    new_correlation_id,
)

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import Request

_logger = get_logger("handlers.gcp")

#: Ruta del aviso de fin de relación; se compara por igualdad.
_RELATIONSHIP_ENDED_PATH = "/v1/subjects:relationship-ended"

#: Tope del cuerpo del aviso, que solo tiene dos campos cortos.
_MAX_NOTICE_BYTES = 4_096

_container: Container | None = None
#: Verificador de tokens; se reutiliza para conservar las claves públicas en memoria.
_token_verifier: GoogleTokenVerifier | None = None


def get_container() -> Container:
    """Contenedor reutilizado entre peticiones de la misma instancia."""
    global _container
    if _container is None:
        _container = build_container()
    return _container


def reset_container(container: Container | None = None) -> None:
    """Inyecta o limpia el contenedor. Se usa en pruebas."""
    global _container, _token_verifier
    _container = container
    _token_verifier = None


def get_token_verifier() -> GoogleTokenVerifier:
    """Devuelve el verificador de tokens de Google, construido desde la configuración."""
    global _token_verifier
    if _token_verifier is None:
        container = get_container()
        _token_verifier = GoogleTokenVerifier(
            issuer=container.settings.oidc_issuer,
            audience=container.settings.oidc_audience,
            jwks_uri=container.settings.oidc_jwks_uri,
            config=container.config,
        )
    return _token_verifier


def reset_token_verifier(verifier: GoogleTokenVerifier | None = None) -> None:
    """Inyecta o limpia el verificador de tokens. Se usa en pruebas."""
    global _token_verifier
    _token_verifier = verifier


def _bearer_token(headers: Mapping[str, str]) -> str | None:
    """Token del cliente. Si el gateway reenvió la cabecera original, solo cuenta esa."""
    value = headers.get("x-forwarded-authorization")
    if value is None:
        value = headers.get("authorization")
    parts = (value or "").split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


def _authenticate(headers: Mapping[str, str]) -> VerifiedIdentity | None:
    """Identidad del token, o `None`. Cualquier fallo niega y no se detalla al cliente."""
    token = _bearer_token(headers)
    if token is None:
        return None
    try:
        return get_token_verifier().verify(token)
    except AuthenticationError:
        return None
    except Exception as exc:
        # Configuración o dependencia ausentes: se deniega y queda como error.
        _logger.error(
            "verificador de tokens no disponible",
            code=str(getattr(exc, "code", type(exc).__name__)),
        )
        return None


def _require_fastapi() -> tuple[Any, Any]:
    try:
        import fastapi
        from fastapi.responses import JSONResponse
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise MissingDependencyError("fastapi", "gcp") from exc
    return fastapi, JSONResponse


def create_app() -> Any:
    """Construye la aplicación FastAPI que sirve Cloud Run."""
    fastapi, json_response = _require_fastapi()
    app = fastapi.FastAPI(title="Onboarding Genérico", version="1.0.0")
    # FastAPI resuelve las anotaciones (cadenas, por `from __future__`) contra los
    # globales del módulo. Sin esto, `request: Request` no se resuelve y FastAPI lo
    # trata como parámetro de consulta obligatorio (422). La importación sigue
    # siendo diferida: el módulo se importa sin fastapi.
    globals()["Request"] = fastapi.Request
    container = get_container()
    if container.settings.cloud_provider == "gcp":
        # Sin emisor, audiencia o JWKS todo se negaría y `/healthz` seguiría respondiendo: el
        # despliegue parecería sano. Se falla al arrancar.
        get_token_verifier()

    @app.middleware("http")
    async def authorization_middleware(request: Any, call_next: Any) -> Any:
        """Autenticación y autorización **en el núcleo**, porque el gateway no basta."""
        correlation_id = accepted_correlation_id(request.headers.get("x-correlation-id"))
        # La ruta sale del `scope`: `request.url` puede incorporar la cabecera `Host`.
        path = request.scope["path"]
        if path == "/healthz":
            return await call_next(request)
        identity = _authenticate(request.headers)
        if identity is None:
            return json_response(
                status_code=401,
                content={"error": {"code": "OG_UNAUTHORIZED", "message": "no autenticado"}},
            )
        try:
            container.authorization.assert_authorized(
                identity.principal,
                identity.tenant_id,
                _action_for(request.method, path),
            )
        except AuthorizationError as exc:
            return json_response(status_code=403, content={"error": exc.to_dict()})
        except OnboardingError as exc:
            _logger.warning("autorización rechazada", code=exc.code)
            return json_response(
                status_code=403,
                content={"error": {"code": "OG_UNAUTHORIZED", "message": "no autorizado"}},
            )
        tenant_id = identity.tenant_id.value
        with correlation_scope(correlation_id=correlation_id, tenant_id=tenant_id):
            request.state.principal = identity.principal
            request.state.tenant_id = tenant_id
            request.state.correlation_id = correlation_id
            return await call_next(request)

    @app.exception_handler(OnboardingError)
    async def domain_error_handler(request: Any, exc: OnboardingError) -> Any:
        _logger.warning("error de dominio", code=exc.code)
        return json_response(status_code=exc.http_status, content={"error": exc.to_dict()})

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        # Sin identidad: no dice qué hay detrás.
        return {"status": "ok"}

    @app.post("/v1/sessions", status_code=201)
    async def create_session(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        result = StartSession(container).execute(
            StartSessionCommand(
                tenant_id=request.state.tenant_id,
                subject_ref=str(_required(payload, "subject_ref")),
                country=str(_required(payload, "country")),
                document_type=str(_required(payload, "document_type")),
                tier=str(payload.get("tier", "IAL2")),
                external_ref=payload.get("external_ref"),
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/sessions/{session_id}/uploads", status_code=201)
    async def request_upload(
        session_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        result = RequestUploadTarget(container).execute(
            RequestUploadCommand(
                tenant_id=request.state.tenant_id,
                session_id=session_id,
                slot=str(_required(payload, "slot")),
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/sessions/{session_id}/artifacts")
    async def submit_artifact(
        session_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        result = SubmitDocument(container).execute(
            SubmitDocumentCommand(
                tenant_id=request.state.tenant_id,
                session_id=session_id,
                slot=str(_required(payload, "slot")),
                object_key=str(_required(payload, "object_key")),
                sha256=str(_required(payload, "sha256")),
                content_type=str(payload.get("content_type", "image/jpeg")),
                size_bytes=_int_field(payload, "size_bytes"),
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/sessions/{session_id}/liveness", status_code=201)
    async def start_liveness(session_id: str, request: Request) -> dict[str, Any]:
        result = StartLiveness(container).execute(
            StartLivenessCommand(
                tenant_id=request.state.tenant_id,
                session_id=session_id,
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/sessions/{session_id}/selfie")
    async def submit_selfie(
        session_id: str, payload: dict[str, Any], request: Request
    ) -> dict[str, Any]:
        result = SubmitSelfie(container).execute(
            SubmitSelfieCommand(
                tenant_id=request.state.tenant_id,
                session_id=session_id,
                object_key=str(_required(payload, "object_key")),
                sha256=str(_required(payload, "sha256")),
                liveness_session_id=payload.get("liveness_session_id"),
                size_bytes=_int_field(payload, "size_bytes"),
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/sessions/{session_id}/decision")
    async def decide(session_id: str, request: Request) -> dict[str, Any]:
        result = ResolveDecision(container).execute(
            ResolveDecisionCommand(
                tenant_id=request.state.tenant_id,
                session_id=session_id,
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post("/v1/reviews:next")
    async def assign_next_review(request: Request) -> Any:
        # El revisor es el principal del token: el cuerpo no se lee.
        case = HandleManualReview(container).assign_next(
            AssignCaseCommand(
                tenant_id=request.state.tenant_id,
                reviewer=request.state.principal,
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        if case is None:
            # Un 204 no lleva cuerpo.
            return fastapi.Response(status_code=204)
        return case.as_dict()

    @app.post("/v1/reviews:resolve")
    async def resolve_review(payload: dict[str, Any], request: Request) -> dict[str, Any]:
        result = HandleManualReview(container).resolve(
            ResolveCaseCommand(
                tenant_id=request.state.tenant_id,
                case_id=str(_required(payload, "case_id")),
                reviewer=request.state.principal,
                outcome=str(_required(payload, "outcome")),
                notes_digest=str(payload.get("notes_digest", "")),
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    @app.post(_RELATIONSHIP_ENDED_PATH)
    async def record_relationship_end(request: Request) -> dict[str, Any]:
        # Sin el modelo de FastAPI: su error 422 repite el cuerpo recibido.
        notice = _notice_body(await request.body())
        result = RecordRelationshipEnd(container).execute(
            RecordRelationshipEndCommand(
                tenant_id=request.state.tenant_id,
                subject_ref=notice["subject_ref"],
                ended_at=notice["ended_at"],
                principal=request.state.principal,
                correlation_id=request.state.correlation_id,
            )
        )
        return result.as_dict()

    return app


def _required(payload: Mapping[str, Any], name: str) -> Any:
    """Campo obligatorio del cuerpo; si falta, 400 con solo el nombre del campo.

    Es explícito a propósito: un `KeyError` que nazca dentro de un caso de uso es
    un error de programación y debe seguir siendo un 500, no esconderse como 400.
    """
    if name not in payload:
        raise ValidationError(f"falta el campo '{name}'")
    return payload[name]


def _int_field(payload: Mapping[str, Any], name: str) -> int:
    """Entero del cuerpo; 0 si falta. El error nombra el campo, nunca su contenido.

    El mensaje de la excepción de la biblioteca repite el valor y el servidor lo registraría.
    """
    try:
        return int(payload.get(name, 0))
    except (TypeError, ValueError, OverflowError):
        raise ValidationError(f"{name} debe ser un número entero", field=name) from None


def _notice_body(raw: bytes) -> dict[str, Any]:
    """Cuerpo del aviso de fin de relación: un objeto JSON acotado con sus dos campos.

    Los errores nombran el campo, nunca su contenido.
    """
    if raw is None or len(raw) > _MAX_NOTICE_BYTES:
        raise ValidationError("cuerpo ausente o demasiado grande", field="body")
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValidationError("el cuerpo debe ser un objeto JSON", field="body") from None
    if not isinstance(parsed, dict):
        raise ValidationError("el cuerpo debe ser un objeto JSON", field="body")
    for name in ("subject_ref", "ended_at"):
        if name not in parsed:
            raise ValidationError(f"falta el campo '{name}'", field=name)
    return parsed


def _action_for(method: str, path: str) -> str:
    # Por igualdad y antes de las reglas por fragmento: ninguna otra ruta obtiene esta acción.
    if method == "POST" and path == _RELATIONSHIP_ENDED_PATH:
        return "subjects:lifecycle"
    if path.endswith("/sessions") and method == "POST":
        return "session:create"
    if any(part in path for part in ("/artifacts", "/selfie", "/liveness", "/uploads")):
        return "session:submit_artifact"
    if "/decision" in path:
        return "session:decide"
    if "/reviews" in path:
        return "review:resolve" if method in {"POST", "PUT", "PATCH"} else "review:read"
    if "/purge" in path:
        return "tenant:purge"
    return "session:read"


def purge_job(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Cloud Run job de purga, disparado por Cloud Scheduler.

    Se ejecuta como job y no como servicio a propósito: la purga puede durar
    más que el timeout de petición de un servicio, y su unidad de trabajo es
    un barrido completo, no una petición.
    """
    data = dict(payload or {})
    session_id = data.get("session_id")
    # Un identificador vacío no debe convertirse en un barrido de todo el inquilino.
    if "session_id" in data and (not isinstance(session_id, str) or not session_id):
        raise ValidationError("session_id debe ser un texto no vacío", field="session_id")
    with correlation_scope(correlation_id=accepted_correlation_id(data.get("correlation_id"))):
        return _purge(
            PurgeCommand(
                tenant_id=str(data["tenant_id"]),
                principal=str(data.get("principal", "svc-gdpr")),
                session_id=session_id,
                shred_tenant_key=_flag(data, "shred_tenant_key"),
                dry_run=_flag(data, "dry_run"),
            )
        )


class PurgeIncompleteError(OnboardingError):
    """Quedó algo sin purgar: el trabajo debe contar como fallido."""

    code = "OG_PURGE_INCOMPLETE"


def _flag(data: Mapping[str, Any], name: str) -> bool:
    """Bandera booleana real: un texto como ``"false"`` no puede activar nada."""
    value = data.get(name, False)
    if not isinstance(value, bool):
        raise ValidationError(f"{name} debe ser un booleano", field=name)
    return value


def _purge(command: PurgeCommand) -> dict[str, Any]:
    result = PurgeTenantData(get_container()).execute(command)
    _logger.info(
        "purga completada",
        sessions_purged=len(result.sessions_purged),
        objects_deleted=result.objects_deleted,
        key_shredded=result.key_shredded,
        dry_run=result.dry_run,
    )
    return result.as_dict()


def retention_sweep_job() -> dict[str, Any]:
    """Barrido de retención sobre los inquilinos de `OG_TENANT_IDS`.

    Un inquilino que falla no detiene a los demás; si algo queda sin purgar, lanza
    tras recorrerlos todos.
    """
    with correlation_scope(correlation_id=new_correlation_id()):
        tenants = load_settings().tenant_ids
        if not tenants:
            # Un barrido que no recorre a nadie no debe pasar por exitoso.
            raise ConfigurationError("OG_TENANT_IDS está vacía", variable="OG_TENANT_IDS")
        results: list[dict[str, Any]] = []
        failed = 0
        for tenant in tenants:
            try:
                outcome = _purge(PurgeCommand(tenant_id=tenant))
            except Exception as exc:
                code = str(getattr(exc, "code", type(exc).__name__))
            else:
                results.append(outcome)
                if not outcome["failed"] and not outcome.get("offboarding_error"):
                    continue
                code = "OG_PURGE_INCOMPLETE"
            _logger.error("barrido de purga sin completar", code=code, tenant=tenant)
            failed += 1
        if failed:
            raise PurgeIncompleteError(
                f"barrido de purga incompleto: {failed} de {len(tenants)} inquilinos"
            )
        return {"mode": "RETENTION_SWEEP", "results": results}


def expire_sessions_job(payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Cloud Run job que vence las sesiones sin decidir, disparado por Cloud Scheduler.

    Con `tenant_id` barre ese inquilino, que debe estar en `OG_TENANT_IDS`; sin él, todos.
    Si alguno falla, lanza tras recorrerlos todos.
    """
    data = dict(payload or {})
    with correlation_scope(correlation_id=accepted_correlation_id(data.get("correlation_id"))):
        requested = str(data["tenant_id"]) if data.get("tenant_id") else None
        tenants = sweep_tenants(requested, load_settings().tenant_ids)
        results = expire_tenants(get_container(), tenants)
        return {"mode": "EXPIRY_SWEEP", "results": results}


__all__ = [
    "PurgeIncompleteError",
    "create_app",
    "expire_sessions_job",
    "get_container",
    "get_token_verifier",
    "purge_job",
    "reset_container",
    "reset_token_verifier",
    "retention_sweep_job",
]
