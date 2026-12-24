"""Configuración del proceso, leída de variables de entorno.

Principios:

- **Valores por defecto seguros**: el proveedor de nube por defecto es
  ``inmemory`` (nada sale del proceso), la redacción de PII está activa y el
  emisor del veredicto por defecto es ``SIGNALS_ONLY``, que es el único
  compatible con todas las jurisdicciones cubiertas.
- **Validación temprana**: un valor fuera de rango falla al arrancar, no en la
  primera petición.
- `ConfigPort` y `SecretsPort` están separados a propósito (ver brecha 9 de la
  referencia de paridad GCP: en GCP todo iría a Secret Manager, con un tope de
  600 lecturas/min por proyecto, inadecuado como almacén de configuración).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

from .domain.value_objects import TenantId
from .errors import ConfigurationError, ValidationError

ENV_PREFIX: Final[str] = "OG_"

#: Tope de vigencia del material de clave en caché: acota cuánto tarda una destrucción.
KEY_CACHE_MAX_TTL_SECONDS: Final[int] = 300

#: Proveedores de nube soportados por el composition root.
SUPPORTED_CLOUD_PROVIDERS: Final[frozenset[str]] = frozenset({"inmemory", "aws", "gcp"})

#: Emisores del veredicto (ver doc 04 §4.3). ``MIDDLEWARE`` está prohibido en BO.
SUPPORTED_DECISION_ISSUERS: Final[frozenset[str]] = frozenset(
    {"MIDDLEWARE", "SIGNALS_ONLY", "REQUESTER_CONFIRMS"}
)


_DESTINATION_RE = re.compile(r"[a-z][a-z0-9-]{1,62}")


def _database_key(name: str) -> str:
    """Nombre de base de Firestore para comparar: sin nombre es la base `(default)`."""
    return name.strip().lower() or "(default)"


def _get(env: Mapping[str, str], name: str, default: str) -> str:
    return env.get(ENV_PREFIX + name, default).strip()


def _get_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name, "true" if default else "false").lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigurationError(
        f"{ENV_PREFIX}{name} debe ser un booleano", variable=ENV_PREFIX + name, value=raw
    )


def _get_int(env: Mapping[str, str], name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = _get(env, name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(
            f"{ENV_PREFIX}{name} debe ser un entero", variable=ENV_PREFIX + name, value=raw
        ) from exc
    if not minimum <= value <= maximum:
        raise ConfigurationError(
            f"{ENV_PREFIX}{name} fuera de rango [{minimum}, {maximum}]",
            variable=ENV_PREFIX + name,
            value=value,
        )
    return value


def _get_float(
    env: Mapping[str, str], name: str, default: float, *, minimum: float, maximum: float
) -> float:
    raw = _get(env, name, str(default))
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigurationError(
            f"{ENV_PREFIX}{name} debe ser un número", variable=ENV_PREFIX + name, value=raw
        ) from exc
    if not minimum <= value <= maximum:
        raise ConfigurationError(
            f"{ENV_PREFIX}{name} fuera de rango [{minimum}, {maximum}]",
            variable=ENV_PREFIX + name,
            value=value,
        )
    return value


def _tenant_ids(name: str, value: str) -> tuple[str, ...]:
    """Lista de inquilinos separada por comas; un identificador mal escrito es un error."""
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    try:
        return tuple(TenantId(item).value for item in items)
    except ValidationError as exc:
        raise ConfigurationError(
            f"{ENV_PREFIX}{name} contiene un identificador de inquilino inválido",
            variable=ENV_PREFIX + name,
        ) from exc


def _client_ids(env: Mapping[str, str], value: str) -> tuple[str, ...]:
    """Lista separada por comas. Definida pero sin elementos es un error, no «cualquiera»."""
    name = ENV_PREFIX + "COGNITO_ALLOWED_CLIENT_IDS"
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    if env.get(name, "") and not items:
        raise ConfigurationError(f"{name} está definida pero no contiene clientes", variable=name)
    return items


@dataclass(frozen=True, slots=True)
class Settings:
    """Configuración inmutable del proceso."""

    environment: str = "dev"
    cloud_provider: str = "inmemory"
    region: str = "us-east-1"
    service_name: str = "onboarding-generico"
    #: Proyecto de GCP. Vacío con `cloud_provider` distinto de `gcp`.
    gcp_project: str = ""
    #: Base de datos de Firestore que usa el runtime de Google.
    firestore_database: str = "(default)"
    #: Segunda base de Firestore, con la configuración de plataforma (configuración y concesiones
    #: de inquilinos, catálogo, specs y registro de cambios). La API y la purga solo la leen
    #: (ADR-0023). Sin valor por defecto: con `gcp` es obligatoria y distinta de la otra.
    firestore_platform_database: str = ""
    #: Cuenta de servicio con la que se firman las URL en Google (sin clave local).
    signer_service_account: str = ""
    #: Emisor, claves públicas y audiencia de los tokens de los comercios en Google.
    oidc_issuer: str = ""
    oidc_jwks_uri: str = ""
    oidc_audience: str = ""
    #: Procesador de Document AI y su ubicación.
    documentai_processor_id: str = ""
    documentai_location: str = "us"
    #: Identificador del modelo de Claude en Amazon Bedrock (modelo o perfil de inferencia).
    #: Sin valor por defecto; se comprueba en la primera extracción.
    bedrock_model_id: str = ""
    #: Identificador del modelo de Claude en Vertex AI. Sin valor por defecto: se elige uno
    #: disponible en `vertex_location`.
    vertex_model_id: str = ""
    #: Punto de acceso de Claude en Vertex: `us` o `eu` (multirregión), `global` o una región.
    #: La decisión vigente es `us`. Con `global`, la imagen del documento puede procesarse
    #: fuera de Estados Unidos. La forma se comprueba al usarlo: un valor erróneo no debe
    #: impedir la purga.
    vertex_location: str = "us"

    # Identidad (AWS)
    #: Grupo de usuarios de Cognito que emite los tokens. Vacío: el autorizador deniega todo.
    cognito_user_pool_id: str = ""
    #: Clientes de aplicación admitidos. Vacío: cualquier cliente del grupo.
    cognito_allowed_client_ids: tuple[str, ...] = ()

    # Observabilidad
    log_level: str = "INFO"
    redact_pii: bool = True
    telemetry_enabled: bool = True

    # Almacenamiento de objetos
    artifact_bucket: str = "og-dev-artifacts"
    #: Depósito de datos biométricos (selfie, video y foto de referencia). Vacío: se usa el
    #: de artefactos (compatibilidad local); ver `biometrics_bucket_name`.
    biometrics_bucket: str = ""
    #: Depósito de especificaciones de flujo publicadas. Obligatorio para usarlas en AWS.
    specs_bucket: str = ""
    presign_ttl_seconds: int = 900

    # Sesión
    session_ttl_seconds: int = 3600
    capture_window_seconds: int = 1800
    max_artifact_bytes: int = 12_000_000

    # Criptografía
    key_cache_ttl_seconds: int = 300
    key_cache_max_entries: int = 512
    #: Alias o llavero de claves que usa el adaptador de Google. AWS no lo usa: cifra con
    #: `storage_kms_key_arn` o con la CMK del inquilino dedicado.
    kms_key_alias: str = ""
    #: ARN de la clave que la política del bucket exige en cada escritura (`SSEKMSKeyId`) y
    #: con la que Rekognition cifra lo que genera. Un alias no sirve: la política compara el ARN.
    storage_kms_key_arn: str = ""
    #: Inquilinos del plan dedicado, con CMK propia (`alias/og-{env}-tenant-<tid>`).
    dedicated_key_tenants: tuple[str, ...] = ()
    #: Inquilinos que recorre el barrido de retención.
    tenant_ids: tuple[str, ...] = ()

    # Decisión
    default_decision_issuer: str = "SIGNALS_ONLY"
    face_match_min_similarity: float = 0.82
    face_match_grey_band_low: float = 0.74
    #: Apagado: toda coincidencia facial va a revisión humana (ADR-0021). No encender sin
    #: antifalsificación activa, orientación de imagen normalizada o verificada igual en
    #: Textract y Rekognition, y calibración con fotos reales.
    document_face_auto_match: bool = False
    liveness_min_score: float = 0.90
    ocr_min_field_confidence: float = 0.85

    # Composición
    flow_spec_namespace: str = "GLOBAL"

    # Orquestación e integración (AWS)
    #: ARN de la máquina de estados. Vacío mientras se despliega sin orquestador.
    state_machine_arn: str = ""
    #: Nombre del bus de eventos de integración.
    event_bus_name: str = ""

    # Aprovisionamiento (operador)
    #: Nombre que el operador da al destino (p. ej. `cliente-prd`); distingue dos cuentas con el
    #: mismo `environment`. No es el número de cuenta.
    destination_name: str = ""

    #: Nombres de variable efectivamente leídos, útil para diagnósticos.
    read_variables: tuple[str, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        if self.cloud_provider not in SUPPORTED_CLOUD_PROVIDERS:
            raise ConfigurationError(
                "Proveedor de nube no soportado",
                variable=ENV_PREFIX + "CLOUD_PROVIDER",
                value=self.cloud_provider,
                supported=sorted(SUPPORTED_CLOUD_PROVIDERS),
            )
        if self.default_decision_issuer not in SUPPORTED_DECISION_ISSUERS:
            raise ConfigurationError(
                "Emisor del veredicto no soportado",
                variable=ENV_PREFIX + "DEFAULT_DECISION_ISSUER",
                value=self.default_decision_issuer,
            )
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigurationError(
                "Nivel de log no soportado",
                variable=ENV_PREFIX + "LOG_LEVEL",
                value=self.log_level,
            )
        if self.cloud_provider == "gcp" and not self.gcp_project:
            raise ConfigurationError(
                "OG_GCP_PROJECT es obligatorio con OG_CLOUD_PROVIDER=gcp",
                variable=ENV_PREFIX + "GCP_PROJECT",
            )
        if self.cloud_provider == "gcp" and (
            not self.firestore_platform_database.strip()
            or _database_key(self.firestore_platform_database)
            == _database_key(self.firestore_database)
        ):
            raise ConfigurationError(
                "OG_FIRESTORE_PLATFORM_DATABASE es obligatoria con OG_CLOUD_PROVIDER=gcp y debe "
                "ser distinta de OG_FIRESTORE_DATABASE",
                variable=ENV_PREFIX + "FIRESTORE_PLATFORM_DATABASE",
            )
        if self.face_match_grey_band_low > self.face_match_min_similarity:
            raise ConfigurationError(
                "El piso de la banda gris no puede superar el umbral de similitud",
                grey_band_low=self.face_match_grey_band_low,
                min_similarity=self.face_match_min_similarity,
            )

        if self.destination_name and not _DESTINATION_RE.fullmatch(self.destination_name):
            raise ConfigurationError(
                "OG_DESTINATION_NAME admite 2-63 caracteres [a-z0-9-] y empieza por letra",
                variable=ENV_PREFIX + "DESTINATION_NAME",
            )

    @property
    def is_production(self) -> bool:
        # `prd` es el nombre del entorno en Terraform (`envs/prd`).
        return self.environment in {"prd", "prod", "production"}

    @property
    def biometrics_bucket_name(self) -> str:
        """Depósito efectivo de biometría: el propio, o el de artefactos si no se definió."""
        return self.biometrics_bucket or self.artifact_bucket

    def resource_name(self, component: str) -> str:
        """Nomenclatura obligatoria del proyecto: ``og-{env}-{componente}``."""
        return f"og-{self.environment}-{component}"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Construye `Settings` desde el entorno, validando cada valor.

    Se pasa `env` explícitamente en las pruebas para no depender de
    `os.environ` del proceso.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    read = tuple(sorted(k for k in source if k.startswith(ENV_PREFIX)))

    settings = Settings(
        environment=_get(source, "ENVIRONMENT", "dev"),
        cloud_provider=_get(source, "CLOUD_PROVIDER", "inmemory").lower(),
        region=_get(source, "REGION", "us-east-1"),
        service_name=_get(source, "SERVICE_NAME", "onboarding-generico"),
        gcp_project=_get(source, "GCP_PROJECT", ""),
        firestore_database=_get(source, "FIRESTORE_DATABASE", "(default)"),
        firestore_platform_database=_get(source, "FIRESTORE_PLATFORM_DATABASE", ""),
        signer_service_account=_get(source, "SIGNER_SERVICE_ACCOUNT", ""),
        oidc_issuer=_get(source, "OIDC_ISSUER", ""),
        oidc_jwks_uri=_get(source, "OIDC_JWKS_URI", ""),
        oidc_audience=_get(source, "OIDC_AUDIENCE", ""),
        documentai_processor_id=_get(source, "DOCUMENTAI_PROCESSOR_ID", ""),
        documentai_location=_get(source, "DOCUMENTAI_LOCATION", "us"),
        bedrock_model_id=_get(source, "BEDROCK_MODEL_ID", ""),
        vertex_model_id=_get(source, "VERTEX_MODEL_ID", ""),
        vertex_location=_get(source, "VERTEX_LOCATION", "us"),
        cognito_user_pool_id=_get(source, "COGNITO_USER_POOL_ID", ""),
        cognito_allowed_client_ids=_client_ids(
            source, _get(source, "COGNITO_ALLOWED_CLIENT_IDS", "")
        ),
        log_level=_get(source, "LOG_LEVEL", "INFO").upper(),
        redact_pii=_get_bool(source, "REDACT_PII", True),
        telemetry_enabled=_get_bool(source, "TELEMETRY_ENABLED", True),
        artifact_bucket=_get(source, "ARTIFACT_BUCKET", "og-dev-artifacts"),
        biometrics_bucket=_get(source, "BIOMETRICS_BUCKET", ""),
        specs_bucket=_get(source, "SPECS_BUCKET", ""),
        presign_ttl_seconds=_get_int(
            source, "PRESIGN_TTL_SECONDS", 900, minimum=60, maximum=43_200
        ),
        session_ttl_seconds=_get_int(
            source, "SESSION_TTL_SECONDS", 3600, minimum=300, maximum=604_800
        ),
        capture_window_seconds=_get_int(
            source, "CAPTURE_WINDOW_SECONDS", 1800, minimum=120, maximum=604_800
        ),
        max_artifact_bytes=_get_int(
            source, "MAX_ARTIFACT_BYTES", 12_000_000, minimum=1_000, maximum=50_000_000
        ),
        key_cache_ttl_seconds=_get_int(
            source, "KEY_CACHE_TTL_SECONDS", 300, minimum=1, maximum=KEY_CACHE_MAX_TTL_SECONDS
        ),
        key_cache_max_entries=_get_int(
            source, "KEY_CACHE_MAX_ENTRIES", 512, minimum=1, maximum=100_000
        ),
        kms_key_alias=_get(source, "KMS_KEY_ALIAS", ""),
        storage_kms_key_arn=_get(source, "STORAGE_KMS_KEY_ARN", ""),
        dedicated_key_tenants=_tenant_ids(
            "DEDICATED_KEY_TENANTS", _get(source, "DEDICATED_KEY_TENANTS", "")
        ),
        tenant_ids=_tenant_ids("TENANT_IDS", _get(source, "TENANT_IDS", "")),
        default_decision_issuer=_get(source, "DEFAULT_DECISION_ISSUER", "SIGNALS_ONLY").upper(),
        face_match_min_similarity=_get_float(
            source, "FACE_MATCH_MIN_SIMILARITY", 0.82, minimum=0.0, maximum=1.0
        ),
        face_match_grey_band_low=_get_float(
            source, "FACE_MATCH_GREY_BAND_LOW", 0.74, minimum=0.0, maximum=1.0
        ),
        document_face_auto_match=_get_bool(source, "DOCUMENT_FACE_AUTO_MATCH", False),
        liveness_min_score=_get_float(source, "LIVENESS_MIN_SCORE", 0.90, minimum=0.0, maximum=1.0),
        ocr_min_field_confidence=_get_float(
            source, "OCR_MIN_FIELD_CONFIDENCE", 0.85, minimum=0.0, maximum=1.0
        ),
        flow_spec_namespace=_get(source, "FLOW_SPEC_NAMESPACE", "GLOBAL"),
        state_machine_arn=_get(source, "STATE_MACHINE_ARN", ""),
        event_bus_name=_get(source, "EVENT_BUS_NAME", ""),
        destination_name=_get(source, "DESTINATION_NAME", ""),
        read_variables=read,
    )
    return settings


__all__ = [
    "ENV_PREFIX",
    "SUPPORTED_CLOUD_PROVIDERS",
    "SUPPORTED_DECISION_ISSUERS",
    "Settings",
    "load_settings",
]
