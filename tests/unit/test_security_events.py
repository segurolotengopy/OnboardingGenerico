"""Señales de seguridad: cruce de comercios y fallos de descifrado."""

from __future__ import annotations

import ast
import io
import json
import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from onboarding_generico import observability
from onboarding_generico.adapters.aead import AesGcmFieldCipher, TenantKey
from onboarding_generico.adapters.inmemory import InMemoryObjectStorage
from onboarding_generico.domain.value_objects import ObjectRef, TenantId
from onboarding_generico.errors import DecryptionError, KeyDestroyedError, TenantIsolationError

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src" / "onboarding_generico"
_TERRAFORM = _ROOT / "infra" / "terraform" / "modules" / "gcp" / "observability" / "main.tf"

TENANT = TenantId("acme")
OTHER = TenantId("comercio-ajeno")
FOREIGN_KEY = "tenants/comercio-ajeno/sessions/s9/SELFIE"


class _Keys:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    def current_key(self, tenant_id: TenantId) -> TenantKey:
        return self.key_for_version(tenant_id, 1)

    def key_for_version(self, tenant_id: TenantId, version: int) -> TenantKey:
        if self.error is not None:
            raise self.error
        return TenantKey(version, b"k" * 32)

    def derive_key(self, tenant_id: TenantId, *, purpose: str, length: int = 32) -> bytes:
        return b"d" * length


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    observability.configure_logging(level="DEBUG", stream=stream)
    yield stream
    observability.configure_logging(level="CRITICAL")
    logging.getLogger("onboarding_generico").setLevel("CRITICAL")


def _records(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def _cross_tenant_read() -> None:
    ref = ObjectRef.build(scheme="mem", bucket="b", key=FOREIGN_KEY, sha256="c" * 64, size_bytes=1)
    InMemoryObjectStorage(bucket="b").get(TENANT, ref)


def _cross_tenant_decrypt() -> None:
    cipher = AesGcmFieldCipher(_Keys())
    stored = cipher.encrypt_item(OTHER, {"id_number": "D23145890"}, record_id="s-1")
    cipher.decrypt_item(TENANT, stored, record_id="s-1")


@pytest.mark.parametrize("scoped", [False, True], ids=["sin_contexto", "con_contexto"])
@pytest.mark.parametrize(
    ("action", "error", "event"),
    [
        (_cross_tenant_read, TenantIsolationError, "tenant_scope_mismatch"),
        (_cross_tenant_decrypt, DecryptionError, "decryption_failed"),
    ],
    ids=["alcance", "descifrado"],
)
def test_one_warning_names_the_requested_tenant_and_nothing_foreign(
    log: io.StringIO,
    scoped: bool,
    action: Callable[[], None],
    error: type[Exception],
    event: str,
) -> None:
    if scoped:
        with observability.correlation_scope(tenant_id=TENANT.value), pytest.raises(error):
            action()
    else:
        with pytest.raises(error):
            action()

    (record,) = _records(log)
    assert record["severity"] == "WARNING" and record["tenant_id"] == TENANT.value
    assert record["fields"]["event"] == event
    assert set(record["fields"]) == {"event", "detail"}
    text = log.getvalue()
    for secret in (OTHER.value, FOREIGN_KEY, "D23145890", "__og_env__"):
        assert secret not in text


def test_the_client_error_keeps_code_status_and_details(log: io.StringIO) -> None:
    error = observability.tenant_scope_error("texto fijo", tenant_id=TENANT.value, bucket="b")
    assert (error.code, error.http_status) == ("OG_TENANT_ISOLATION", 403)
    assert error.details == {"tenant_id": TENANT.value, "bucket": "b"}
    assert _records(log)[0]["fields"] == {"event": "tenant_scope_mismatch", "detail": "texto fijo"}


def test_a_destroyed_key_leaves_no_signal(log: io.StringIO) -> None:
    cipher = AesGcmFieldCipher(_Keys(KeyDestroyedError("clave destruida")))
    with pytest.raises(KeyDestroyedError):
        cipher.encrypt_item(TENANT, {"id_number": "1"}, record_id="s-1")
    assert _records(log) == []


def test_the_terraform_filters_match_a_real_record(log: io.StringIO) -> None:
    text = _TERRAFORM.read_text(encoding="utf-8")
    searched = re.findall(r'jsonPayload\.([\w.]+)=\\"(\w+)\\"', text)
    assert sorted(value for _, value in searched) == sorted(
        [observability.EVENT_DECRYPTION_FAILED, observability.EVENT_TENANT_SCOPE_MISMATCH]
    )
    for path, value in searched:
        log.seek(0)
        log.truncate()
        observability.report_security_event(value, tenant_id=TENANT.value, detail="x")
        found: Any = _records(log)[0]
        for part in path.split("."):
            found = found[part]
        assert found == value


def _trees(*roots: Path) -> Iterator[tuple[Path, ast.Module]]:
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def test_every_tenant_scope_rejection_goes_through_the_signal() -> None:
    builders = {
        path.relative_to(_SRC).as_posix()
        for path, tree in _trees(_SRC)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", "")) == "TenantIsolationError"
    }
    assert builders == {"observability.py"}


def test_only_the_document_submission_uses_the_cipher() -> None:
    users = {
        path.name
        for path, tree in _trees(_SRC / "application", _SRC / "handlers")
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "cipher"
    }
    assert users == {"submit_document.py"}, (
        "otro punto descifra o cifra: revise la alerta de descifrado de "
        "modules/gcp/observability, que solo mira el servicio"
    )
