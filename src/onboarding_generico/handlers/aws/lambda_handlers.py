"""Manejadores de Lambda, todos con firma `(event, context)`.

Seis entradas:

===================  =====================================================
Manejador            Papel
===================  =====================================================
`lambda_authorizer`  Autorizador de API Gateway (REQUEST authorizer)
`composer`           Resolución y compilación de la spec
`step_dispatch`      Ejecutor de un paso, con cadena de reserva
`gdpr_purge`         Trabajo de purga y crypto-shredding
`api_sessions`       API HTTP de sesiones
`pre_token_generation` Disparador de Cognito que pone `tenant_id` en el token
===================  =====================================================

Dos decisiones de arranque que importan:

1. El contenedor se construye **una vez por contenedor de ejecución** y se
   reutiliza entre invocaciones. Construirlo por invocación añadiría el coste
   de los clientes de boto3 a cada llamada.
2. **La lógica de autorización vive en el núcleo**, no en este archivo. El
   autorizador de Lambda es un envoltorio: GCP API Gateway no admite código
   arbitrario por petición, así que si la lógica estuviera aquí no sería
   portable.

Sobre la memoria: el rango real es **128 MB – 10.240 MB**. No hay ningún
requisito ligado a AVX-512; Lambda documenta AVX2 y `arm64` usa NEON. El
dimensionado se decide midiendo, no por instrucciones vectoriales.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from ...adapters.aws.identity import AuthenticationError, CognitoTokenVerifier
from ...application.expire_stale_sessions import (
    expire_tenants,
    sweep_tenants,
)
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
from ...domain.value_objects import SessionId, TenantId
from ...errors import ConfigurationError, OnboardingError, ValidationError
from ...observability import accepted_correlation_id, correlation_scope, get_logger

_logger = get_logger("handlers.aws")

#: Rutas del aviso de fin de relación; se comparan por igualdad. API Gateway entrega la ruta
#: sin la etapa `v1`; la forma con `v1` es la pública del contrato.
_RELATIONSHIP_ENDED_PATHS: frozenset[str] = frozenset(
    {"/subjects:relationship-ended", "/v1/subjects:relationship-ended"}
)

#: Tope del cuerpo del aviso, que solo tiene dos campos cortos.
_MAX_NOTICE_BYTES = 4_096

#: Contenedor reutilizado entre invocaciones del mismo entorno de ejecución.
_container: Container | None = None
#: Verificador de tokens; se reutiliza para conservar las claves públicas en memoria.
_token_verifier: CognitoTokenVerifier | None = None


def get_container() -> Container:
    """Devuelve el contenedor, construyéndolo en el primer arranque en frío."""
    global _container
    if _container is None:
        _container = build_container()
    return _container


def reset_container(container: Container | None = None) -> None:
    """Inyecta o limpia el contenedor. Se usa en pruebas."""
    global _container, _token_verifier
    _container = container
    _token_verifier = None


def get_token_verifier() -> CognitoTokenVerifier:
    """Devuelve el verificador de tokens de Cognito, construido desde la configuración."""
    global _token_verifier
    if _token_verifier is None:
        settings = get_container().settings
        _token_verifier = CognitoTokenVerifier(
            region=settings.region,
            user_pool_id=settings.cognito_user_pool_id,
            allowed_client_ids=settings.cognito_allowed_client_ids,
        )
    return _token_verifier


def reset_token_verifier(verifier: CognitoTokenVerifier | None = None) -> None:
    """Inyecta o limpia el verificador de tokens. Se usa en pruebas."""
    global _token_verifier
    _token_verifier = verifier


# --------------------------------------------------------------------------
# Autorizador
# --------------------------------------------------------------------------


def lambda_authorizer(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Autorizador REQUEST de API Gateway.

    La identidad sale solo del token de acceso de `Authorization: Bearer`, una vez
    verificado; las demás cabeceras del cliente no cuentan. Devuelve una política
    IAM y un contexto con `tenant_id` y `principal`, que los manejadores de negocio
    leen. **La decisión de permisos la toma el núcleo** (`AuthorizationProvider`),
    no este envoltorio.
    """
    method_arn = str(event.get("methodArn", "*"))
    token = _bearer_token(event)
    if token is None:
        return _policy("anonymous", "Deny", method_arn, {})

    try:
        identity = get_token_verifier().verify(token)
    except AuthenticationError:
        return _policy("anonymous", "Deny", method_arn, {})
    except OnboardingError as exc:
        # Configuración o dependencia ausentes: se deniega y queda como error.
        _logger.error("autorizador mal configurado", code=exc.code)
        return _policy("anonymous", "Deny", method_arn, {})

    principal = identity.principal
    try:
        action = _action_for(str(event.get("httpMethod", "GET")), str(event.get("path", "/")))
        allowed = get_container().authorization.authorize(principal, identity.tenant_id, action)
    except OnboardingError as exc:
        _logger.warning("autorización rechazada", code=exc.code)
        return _policy(principal, "Deny", method_arn, {})

    return _policy(
        principal,
        "Allow" if allowed else "Deny",
        method_arn,
        {"tenant_id": identity.tenant_id.value, "principal": principal},
    )


def _bearer_token(event: Mapping[str, Any]) -> str | None:
    headers = {k.lower(): v for k, v in dict(event.get("headers") or {}).items()}
    parts = str(headers.get("authorization") or "").split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1]


def _policy(
    principal: str, effect: str, resource: str, context: Mapping[str, str]
) -> dict[str, Any]:
    return {
        "principalId": principal,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{"Action": "execute-api:Invoke", "Effect": effect, "Resource": resource}],
        },
        "context": dict(context),
        # El caché del authorizer de API Gateway llega a 3.600 s. Se pierde al
        # portar a GCP, donde hay que replicarlo en proceso con TTL.
        "usageIdentifierKey": principal,
    }


def _action_for(method: str, path: str) -> str:
    # Por igualdad y antes de las reglas por fragmento: ninguna otra ruta obtiene esta acción.
    if method == "POST" and path in _RELATIONSHIP_ENDED_PATHS:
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


# --------------------------------------------------------------------------
# Compositor
# --------------------------------------------------------------------------


def composer(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Resuelve la spec y devuelve el plan compilado más los artefactos.

    Emite ASL y YAML de Cloud Workflows a la vez: mantener ambos emisores
    ejercitados en cada compilación es lo que impide que el destino GCP se
    pudra silenciosamente.
    """
    from ...composer.compiler import FlowCompiler, check_quotas, emit_asl, emit_cloud_workflows

    container = get_container()
    body = _body(event)
    with correlation_scope(correlation_id=_correlation_id(event)):
        resolved = container.spec_registry.resolve(
            # Validado antes de usarlo; el error no repite el valor recibido.
            tenant_id=TenantId(str(body["tenant_id"])).value,
            country=str(body["country"]),
            document_type=str(body["document_type"]),
            tier=str(body.get("tier", "IAL2")),
        )
        report = container.validator.validate(resolved.spec)
        report.raise_if_failed()
        plan = FlowCompiler(report.resolved_capabilities).compile(resolved.spec)
        return _ok(
            {
                "spec": {
                    "key": resolved.ref.key,
                    "version": resolved.ref.version,
                    "content_hash": resolved.ref.content_hash,
                },
                "plan": plan.as_dict(),
                "asl": emit_asl(plan),
                "cloud_workflows_yaml": emit_cloud_workflows(plan),
                "quota_findings": list(check_quotas(plan)),
                "warnings": list(plan.warnings) + [str(w) for w in report.warnings],
            }
        )


# --------------------------------------------------------------------------
# Ejecutor de pasos
# --------------------------------------------------------------------------


def step_dispatch(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Ejecuta un paso del plan con su cadena de proveedores de reserva.

    Recibe **punteros**, nunca binarios: el payload de Step Functions está
    limitado a 256 KiB y el de Cloud Workflows a 512 KB acumulados.
    """
    raise NotImplementedError(
        "Falta decidir el contrato de despacho por capacidad. Cada capacidad tiene una firma de "
        "entrada distinta y hay dos formas de resolverlo: un registro de funciones por capacidad "
        "en este manejador (acopla el manejador al catálogo, pero es explícito) o un despacho "
        "genérico guiado por el esquema de la capacidad (flexible, pero mueve los errores de "
        "contrato de la publicación a la ejecución). La segunda opción anula parte del valor de "
        "la comprobación V5 del validador, así que la decisión no es solo de estilo."
    )


# --------------------------------------------------------------------------
# Purga
# --------------------------------------------------------------------------


def gdpr_purge(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Trabajo de purga. Admite las tres formas con que se lo invoca.

    - ``Records``: lote del stream de la tabla core. Devuelve `batchItemFailures`
      para que Lambda reintente lo que no se purgó y, agotados los intentos, lo
      derive a la cola de fallos.
    - ``{"mode": "RETENTION_SWEEP"}``: barrido programado de los inquilinos de
      `OG_TENANT_IDS`. Si algo queda sin purgar, lanza al terminar. Con ``dry_run`` devuelve
      el informe y solo lanza si ningún inquilino produjo uno.
    - ``{"tenant_id": ...}``: invocación directa sobre un inquilino.
    """
    with correlation_scope(correlation_id=_correlation_id(event)):
        if "Records" in event:
            return _purge_records(event["Records"])
        if event.get("mode") == "RETENTION_SWEEP":
            # Sin esto, un simulacro pedido sobre el barrido borraría de verdad.
            return _ok(_purge_sweep(dry_run=_flag(event, "dry_run")))
        if not event.get("tenant_id"):
            raise ValidationError("evento de purga no reconocido", field="tenant_id")
        session_id = event.get("session_id")
        # Un identificador vacío no debe convertirse en un barrido de todo el inquilino.
        if "session_id" in event and (not isinstance(session_id, str) or not session_id):
            raise ValidationError("session_id debe ser un texto no vacío", field="session_id")
        dry_run = _flag(event, "dry_run")
        outcome = _purge(
            PurgeCommand(
                tenant_id=str(event["tenant_id"]),
                principal=str(event.get("principal", "svc-gdpr")),
                session_id=session_id,
                shred_tenant_key=_flag(event, "shred_tenant_key"),
                dry_run=dry_run,
            )
        )
        # Lo purgado ya quedó hecho; lo pendiente o la baja sin completar deben contar como
        # error. Un simulacro no purga nada: devuelve su informe completo.
        if not dry_run and (outcome["failed"] or outcome.get("offboarding_error")):
            _raise_incomplete(outcome)
        return _ok(outcome)


class PurgeIncompleteError(OnboardingError):
    """Quedó algo sin purgar. Lambda debe contarlo como error."""

    code = "OG_PURGE_INCOMPLETE"


#: El registro recorta las listas más largas: los identificadores van en tandas.
_LOG_BATCH = 20


def _raise_incomplete(outcome: Mapping[str, Any]) -> None:
    """Registra cantidades e identificadores de sesión y lanza, sin datos del titular."""
    code = str(outcome.get("offboarding_error") or PurgeIncompleteError.code)
    failed = list(outcome["failed"])
    purged = len(outcome["sessions_purged"])
    _logger.error(
        "purga directa sin completar",
        code=code,
        sessions_purged=purged,
        objects_deleted=outcome["objects_deleted"],
        retained=len(outcome["retained"]),
        failed=len(failed),
        key_shredded=outcome["key_shredded"],
    )
    for start in range(0, len(failed), _LOG_BATCH):
        _logger.error(
            "purga directa sin completar",
            code=code,
            session_ids=failed[start : start + _LOG_BATCH],
        )
    raise PurgeIncompleteError(
        f"la purga quedó sin completar ({code}): {purged} sesiones purgadas, "
        f"{outcome['objects_deleted']} objetos borrados, {len(failed)} sin purgar"
    )


def _flag(event: Mapping[str, Any], name: str) -> bool:
    """Bandera booleana real: un texto como ``"false"`` no puede activar nada."""
    value = event.get(name, False)
    if not isinstance(value, bool):
        raise ValidationError(f"{name} debe ser un booleano", field=name)
    return value


def _purge(command: PurgeCommand) -> dict[str, Any]:
    result = PurgeTenantData(get_container()).execute(command)
    return {**result.as_dict(), "failed": list(getattr(result, "failed", ()))}


def _purge_records(records: Any) -> dict[str, Any]:
    """Purga cada solicitud del lote; un registro que falla no detiene a los demás.

    Contrato del ítem `ERASURE_REQUEST`: `PK = TENANT#<inquilino>` y `session_id`.
    Sin `session_id` se rechaza: una solicitud de supresión no debe convertirse en
    un barrido. Nunca destruye la clave del inquilino.
    """
    results: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    batch_failures: list[dict[str, str]] = []
    for record in records:
        sequence = ""
        try:
            change = record["dynamodb"]
            sequence = str(change.get("SequenceNumber", ""))
            image = change["NewImage"]
            key = (change.get("Keys") or image)["PK"]["S"]
            prefix, _, tenant = str(key).partition("#")
            if image["entity_type"]["S"] != "ERASURE_REQUEST" or prefix != "TENANT":
                raise ValidationError("el registro no es una solicitud de supresión")
            command = PurgeCommand(
                tenant_id=TenantId(tenant).value,
                session_id=SessionId(str(image["session_id"]["S"])).value,
            )
            outcome = _purge(command)
            results.append(outcome)
            if not outcome["failed"]:
                continue
            code = "OG_PURGE_INCOMPLETE"
        except Exception as exc:
            # Solo el código o el tipo: el mensaje podría citar datos del registro.
            code = str(getattr(exc, "code", type(exc).__name__))
        _logger.error("solicitud de supresión sin completar", code=code, item=sequence)
        failed.append({"item": sequence, "code": code})
        if sequence:
            batch_failures.append({"itemIdentifier": sequence})
    # La fuente admite fallos parciales (`ReportBatchItemFailures`), pero un registro
    # sin número de secuencia no se puede señalar: falla el lote entero.
    unreportable = len(failed) - len(batch_failures)
    if unreportable:
        raise PurgeIncompleteError(
            f"lote de purga incompleto: {len(failed)} registros fallidos, "
            f"{unreportable} sin número de secuencia"
        )
    return {"batchItemFailures": batch_failures, "results": results, "failed": failed}


def _purge_sweep(*, dry_run: bool = False) -> dict[str, Any]:
    """Barrido de retención sobre los inquilinos configurados.

    Si algo queda sin purgar, lanza después de recorrerlos a todos. En un simulacro, lo que
    no se pudo procesar va en `failed` junto a los informes; lanza solo si ninguno produjo
    informe, para que un simulacro vacío no pase por exitoso.
    """
    log = _logger.warning if dry_run else _logger.error
    tenants = load_settings().tenant_ids
    if not tenants:
        # Un barrido que no recorre a nadie no debe pasar por exitoso.
        raise ConfigurationError("OG_TENANT_IDS está vacía", variable="OG_TENANT_IDS")
    results: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    sessions_failed = 0
    for tenant in tenants:
        try:
            outcome = _purge(PurgeCommand(tenant_id=tenant, dry_run=dry_run))
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
        else:
            results.append(outcome)
            if not outcome["failed"] and not outcome.get("offboarding_error"):
                continue
            sessions_failed += len(outcome["failed"])
            code = "OG_PURGE_INCOMPLETE"
        log("barrido de purga sin completar", code=code, tenant=tenant)
        failed.append({"tenant_id": tenant, "code": code})
    if failed and (not dry_run or not results):
        # Se lanza después de recorrer a todos, para que actúen reintento y alarma.
        raise PurgeIncompleteError(
            f"barrido de purga incompleto: {len(failed)} de {len(tenants)} inquilinos, "
            f"{sessions_failed} sesiones sin purgar"
        )
    return {"mode": "RETENTION_SWEEP", "results": results, "failed": failed}


# --------------------------------------------------------------------------
# Vencimiento
# --------------------------------------------------------------------------


def expire_sessions(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """Trabajo programado que vence las sesiones sin decidir.

    - ``{"mode": "EXPIRY_SWEEP"}``: barrido de los inquilinos de `OG_TENANT_IDS`.
    - ``{"tenant_id": ...}``: uno de esos inquilinos; otro se rechaza.

    Devuelve un resultado por inquilino. Si alguno falla, lanza tras recorrerlos todos.
    """
    with correlation_scope(correlation_id=_correlation_id(event)):
        requested: str | None = None
        if event.get("mode") != "EXPIRY_SWEEP":
            if not event.get("tenant_id"):
                raise ValidationError("evento de vencimiento no reconocido", field="tenant_id")
            requested = str(event["tenant_id"])
        tenants = sweep_tenants(requested, load_settings().tenant_ids)
        results = expire_tenants(get_container(), tenants)
        return _ok({"mode": "EXPIRY_SWEEP", "results": results, "failed": []})


# --------------------------------------------------------------------------
# Disparador de Cognito
# --------------------------------------------------------------------------


class TenantNotAssignedError(Exception):
    """No se puede asignar un inquilino: Cognito no debe emitir el token."""


#: Recibe el `clientId` y devuelve su inquilino, o `None` si no tiene.
TenantOfClient = Callable[[str], "str | None"]


def _tenant_from_config(client_id: str) -> str | None:
    """Mapa cliente→inquilino en la configuración de plataforma, que el cliente no controla."""
    return get_container().config.get(f"cognito/clients/{client_id}/tenant_id")


_tenant_of_client: TenantOfClient = _tenant_from_config


def set_tenant_of_client(resolver: TenantOfClient | None = None) -> None:
    """Sustituye la fuente del mapa cliente→inquilino; sin argumento la restablece."""
    global _tenant_of_client
    _tenant_of_client = resolver or _tenant_from_config


def pre_token_generation(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Disparador `pre token generation` V3_0: agrega `tenant_id` al token de acceso.

    Falla cerrado (`docs/05` §3.1 y ADR-0005): sin inquilino asignado se lanza y
    Cognito no emite token. No se usa nada que venga en `request`, que el cliente
    puede influir (`clientMetadata`, `scopes`).
    """
    # Solo clientes máquina a máquina. La resolución por usuario de `docs/05` §3.1
    # no está implementada: asignar a una persona el inquilino del cliente sería
    # incorrecto, así que cualquier otro origen no obtiene token.
    if event.get("triggerSource") != "TokenGeneration_ClientCredentials":
        _logger.warning("token no emitido: origen no admitido")
        raise TenantNotAssignedError("origen de token no admitido")
    client_id = str((event.get("callerContext") or {}).get("clientId") or "")
    tenant = _tenant_of_client(client_id) if client_id else None
    try:
        tenant_id = TenantId(str(tenant or ""))
    except ValidationError:
        _logger.warning("token no emitido: cliente sin inquilino")
        raise TenantNotAssignedError("cliente sin inquilino asignado") from None
    event["response"] = {
        "claimsAndScopeOverrideDetails": {
            "accessTokenGeneration": {"claimsToAddOrOverride": {"tenant_id": tenant_id.value}}
        }
    }
    return event


# --------------------------------------------------------------------------
# API de sesiones
# --------------------------------------------------------------------------


def api_sessions(event: Mapping[str, Any], context: Any) -> dict[str, Any]:
    """API HTTP de sesiones, artefactos, decisión y revisión."""
    # Sonda de salud: sin identidad y sin tocar el contenedor ni sus dependencias.
    if str(event.get("httpMethod", "")).upper() == "GET" and str(event.get("path", "")) in {
        "/healthz",
        "/v1/healthz",
    }:
        return _ok({"status": "ok"})
    container = get_container()
    method = str(event.get("httpMethod", "GET")).upper()
    path = str(event.get("path", "/"))
    relationship_ended = method == "POST" and path in _RELATIONSHIP_ENDED_PATHS
    # El cuerpo del aviso se lee aparte, con su tope y sin repetir su contenido en los errores.
    body = {} if relationship_ended else _body(event)
    authorizer = dict((event.get("requestContext") or {}).get("authorizer") or {})
    # La identidad sale solo del contexto del autorizador. Nunca del cuerpo: un
    # cliente podría declarar el inquilino o el principal que quisiera.
    tenant_id = str(authorizer.get("tenant_id") or "")
    principal = str(authorizer.get("principal") or "")
    correlation_id = _correlation_id(event)
    if not tenant_id or not principal:
        return _error_response(401, "OG_UNAUTHORIZED", "faltan credenciales")

    try:
        with correlation_scope(correlation_id=correlation_id, tenant_id=tenant_id or None):
            if relationship_ended:
                raw = event.get("body")
                notice = _notice_body(
                    raw.encode("utf-8", "surrogatepass") if isinstance(raw, str) else None
                )
                outcome = RecordRelationshipEnd(container).execute(
                    RecordRelationshipEndCommand(
                        tenant_id=tenant_id,
                        subject_ref=notice["subject_ref"],
                        ended_at=notice["ended_at"],
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(outcome.as_dict())

            if method == "POST" and path.endswith("/sessions"):
                result = StartSession(container).execute(
                    StartSessionCommand(
                        tenant_id=tenant_id,
                        subject_ref=str(body["subject_ref"]),
                        country=str(body["country"]),
                        document_type=str(body["document_type"]),
                        tier=str(body.get("tier", "IAL2")),
                        external_ref=body.get("external_ref"),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(result.as_dict(), status=201)

            if method == "POST" and path.endswith("/uploads"):
                upload_result = RequestUploadTarget(container).execute(
                    RequestUploadCommand(
                        tenant_id=tenant_id,
                        session_id=_session_id_from_path(path),
                        slot=str(body["slot"]),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(upload_result.as_dict(), status=201)

            if method == "POST" and path.endswith("/artifacts"):
                document_result = SubmitDocument(container).execute(
                    SubmitDocumentCommand(
                        tenant_id=tenant_id,
                        session_id=_session_id_from_path(path),
                        slot=str(body["slot"]),
                        object_key=str(body["object_key"]),
                        sha256=str(body["sha256"]),
                        content_type=str(body.get("content_type", "image/jpeg")),
                        size_bytes=_int_field(body, "size_bytes"),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(document_result.as_dict())

            if method == "POST" and path.endswith("/liveness"):
                liveness_result = StartLiveness(container).execute(
                    StartLivenessCommand(
                        tenant_id=tenant_id,
                        session_id=_session_id_from_path(path),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(liveness_result.as_dict(), status=201)

            if method == "POST" and path.endswith("/selfie"):
                selfie_result = SubmitSelfie(container).execute(
                    SubmitSelfieCommand(
                        tenant_id=tenant_id,
                        session_id=_session_id_from_path(path),
                        object_key=str(body["object_key"]),
                        sha256=str(body["sha256"]),
                        liveness_session_id=body.get("liveness_session_id"),
                        size_bytes=_int_field(body, "size_bytes"),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(selfie_result.as_dict())

            if method == "POST" and path.endswith("/decision"):
                decision = ResolveDecision(container).execute(
                    ResolveDecisionCommand(
                        tenant_id=tenant_id,
                        session_id=_session_id_from_path(path),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(decision.as_dict())

            if method == "POST" and path.endswith("/reviews:next"):
                case = HandleManualReview(container).assign_next(
                    AssignCaseCommand(
                        tenant_id=tenant_id,
                        reviewer=principal,
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                if case is None:
                    # Un 204 no lleva cuerpo.
                    return {"statusCode": 204, "headers": {}, "body": ""}
                return _ok(case.as_dict())

            if method == "POST" and path.endswith("/reviews:resolve"):
                resolution = HandleManualReview(container).resolve(
                    ResolveCaseCommand(
                        tenant_id=tenant_id,
                        case_id=str(body["case_id"]),
                        reviewer=principal,
                        outcome=str(body["outcome"]),
                        notes_digest=str(body.get("notes_digest", "")),
                        principal=principal,
                        correlation_id=correlation_id,
                    )
                )
                return _ok(resolution.as_dict())

            return _error_response(404, "OG_NOT_FOUND", "ruta no encontrada")
    except OnboardingError as exc:
        # El alcance de la petición ya se cerró: se vuelve a abrir para atribuir la línea.
        with correlation_scope(correlation_id=correlation_id, tenant_id=tenant_id):
            _logger.warning("error de dominio", code=exc.code, http_status=exc.http_status)
        return _error_response(exc.http_status, exc.code, exc.message, exc.details)
    except KeyError as exc:
        return _error_response(400, "OG_VALIDATION", f"falta el campo {exc}")


# --------------------------------------------------------------------------
# Auxiliares
# --------------------------------------------------------------------------


def _session_id_from_path(path: str) -> str:
    """Identificador de sesión de la ruta `.../sessions/{id}/...`; nunca del cuerpo."""
    segments = [segment for segment in path.split("/") if segment]
    if "sessions" in segments:
        index = segments.index("sessions") + 1
        if index < len(segments):
            return segments[index]
    raise ValidationError("falta el identificador de sesión en la ruta", field="session_id")


def _body(event: Mapping[str, Any]) -> dict[str, Any]:
    raw = event.get("body")
    if raw is None:
        return {k: v for k, v in event.items() if k not in {"headers", "requestContext"}}
    if isinstance(raw, Mapping):
        return dict(raw)
    parsed = json.loads(raw)
    return dict(parsed) if isinstance(parsed, dict) else {}


def _int_field(body: Mapping[str, Any], name: str) -> int:
    """Entero del cuerpo; 0 si falta. El error nombra el campo, nunca su contenido.

    El mensaje de la excepción de la biblioteca repite el valor, y Lambda lo registraría
    tal cual si escapara: por eso se descarta.
    """
    try:
        return int(body.get(name, 0))
    except (TypeError, ValueError, OverflowError):
        raise ValidationError(f"{name} debe ser un número entero", field=name) from None


def _notice_body(raw: bytes | None) -> dict[str, Any]:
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


def _correlation_id(event: Mapping[str, Any]) -> str:
    headers = {k.lower(): v for k, v in dict(event.get("headers") or {}).items()}
    return accepted_correlation_id(headers.get("x-correlation-id"))


def _ok(payload: Mapping[str, Any], *, status: int = 200) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(dict(payload), ensure_ascii=False, default=str),
    }


def _error_response(
    status: int, code: str, message: str, details: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(
            {"error": {"code": code, "message": message, "details": dict(details or {})}},
            ensure_ascii=False,
            default=str,
        ),
    }


__all__ = [
    "PurgeIncompleteError",
    "TenantNotAssignedError",
    "api_sessions",
    "composer",
    "gdpr_purge",
    "get_container",
    "get_token_verifier",
    "lambda_authorizer",
    "pre_token_generation",
    "reset_container",
    "reset_token_verifier",
    "set_tenant_of_client",
    "step_dispatch",
]
