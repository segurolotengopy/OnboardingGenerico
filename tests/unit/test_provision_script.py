"""`scripts/provision.py`: argumentos, códigos de salida y salida sin secretos."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

import pytest
from provisioning_support import PROVIDERS, spec_document

from onboarding_generico.adapters.inmemory.provisioning import InMemoryProvisioningRepository
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.ports.provisioning import ProvisioningChangeSet, TenantConfigChange

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "provision.py"


@pytest.fixture()
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("provision_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def repository(script: ModuleType, monkeypatch: pytest.MonkeyPatch) -> Any:
    built = InMemoryProvisioningRepository()
    for client in ("req", "rev"):
        built.bind_client(client, TenantId("acme"))
    monkeypatch.setattr(script, "build_provisioning", lambda settings: built)
    return built


@pytest.fixture()
def onboard(tmp_path: Path) -> list[str]:
    request = tmp_path / "alta.json"
    providers = [
        {"capability": str(c), "provider_id": p, "countries": ["*"]} for c, p in PROVIDERS.items()
    ]
    request.write_text(json.dumps({"tenant_id": "acme", "providers": providers}), "utf-8")
    spec = tmp_path / "flujo.json"
    spec.write_text(json.dumps(spec_document()), "utf-8")
    return [
        "onboard",
        "--request",
        str(request),
        "--spec",
        str(spec),
        "--requester-client",
        "req",
        "--reviewer-client",
        "rev",
    ]


def _hash(output: str) -> str:
    found = re.search(r"Huella del plan: ([0-9a-f]{64})", output)
    assert found
    return found.group(1)


def test_simulates_by_default_and_applies_only_the_confirmed_hash(
    script: ModuleType,
    repository: InMemoryProvisioningRepository,
    onboard: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert script.main(onboard) == 0
    output = capsys.readouterr().out
    assert repository.snapshot().revision == 0
    for expected in ("concesiones req: +session:create", "catálogo", "Umbrales efectivos"):
        assert expected in output
    assert "Destino: inmemory" in output
    apply = [*onboard, "--apply", "--actor", "operador", "--plan"]
    assert script.main([*apply, _hash(output)]) == 2
    assert repository.snapshot().revision == 0
    apply = [*onboard, "--allow-inmemory", "--apply", "--actor", "operador", "--plan"]
    assert script.main([*apply, "0" * 64]) == 1
    assert repository.snapshot().revision == 0
    assert script.main([*apply, _hash(output)]) == 0
    assert repository.snapshot().revision == 1
    assert "Renueve la función de la API" in capsys.readouterr().out


def test_exit_codes(
    script: ModuleType,
    repository: InMemoryProvisioningRepository,
    onboard: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert script.main([*onboard[:-1], "nadie"]) == 1
    assert script.main([*onboard, "--apply"]) == 2
    broken = tmp_path / "roto.json"
    broken.write_text("{", "utf-8")
    assert script.main(["publish-global", "--spec", str(broken)]) == 2

    class _SdkError(Exception):
        response: ClassVar = {"Error": {"Code": "AccessDeniedException"}}

    def fail() -> None:
        raise _SdkError("arn:aws:iam::123456789012:role/operador")

    monkeypatch.setattr(repository.__class__, "snapshot", lambda self: fail())
    capsys.readouterr()
    assert script.main(onboard) == 3
    error = capsys.readouterr().err
    assert "AccessDeniedException" in error
    assert "arn:" not in error


def test_an_oversized_input_file_is_invalid_input(
    script: ModuleType, repository: InMemoryProvisioningRepository, tmp_path: Path
) -> None:
    huge = tmp_path / "enorme.json"
    huge.write_text(" " * (script.MAX_INPUT_BYTES + 1), "utf-8")
    assert script.main(["publish-global", "--spec", str(huge)]) == 2


def test_unknown_stored_fields_are_named_but_never_printed(
    script: ModuleType,
    repository: InMemoryProvisioningRepository,
    onboard: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    stored = {"active": True, "webhook_secret": "valor-que-no-se-muestra"}
    repository.apply(
        ProvisioningChangeSet("op", "h", (TenantConfigChange("acme", None, stored),)),
        expected_revision=0,
    )
    script.main(onboard)
    captured = capsys.readouterr()
    assert "valor-que-no-se-muestra" not in captured.out + captured.err


def test_verify_chain_only_reads_and_the_acknowledgement_needs_apply(
    script: ModuleType, repository: Any, onboard: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert script.main(["verify-chain"]) == 0
    assert "El registro de cambios verifica." in capsys.readouterr().out
    assert repository.log == []
    assert script.main([*onboard, "--acknowledge-chain-break", "motivo"]) == 2


def test_apply_on_aws_needs_a_declared_destination_name(
    script: ModuleType,
    onboard: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OG_CLOUD_PROVIDER", "aws")
    monkeypatch.delenv("OG_DESTINATION_NAME", raising=False)
    assert script.main([*onboard, "--apply", "--plan", "0" * 64, "--actor", "op"]) == 2
    assert "OG_DESTINATION_NAME" in capsys.readouterr().err
    monkeypatch.setenv("OG_DESTINATION_NAME", "123456789012")
    assert script.main(onboard) == 2


def test_suspend_simulates_and_applies_the_confirmed_hash(
    script: ModuleType,
    repository: InMemoryProvisioningRepository,
    onboard: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert script.main(onboard) == 0
    plan_hash = _hash(capsys.readouterr().out)
    assert (
        script.main([*onboard, "--apply", "--actor", "op", "--plan", plan_hash, "--allow-inmemory"])
        == 0
    )
    capsys.readouterr()
    suspend = [
        "suspend",
        "--tenant-id",
        "acme",
        "--requester-client",
        "req",
        "--reviewer-client",
        "rev",
    ]

    assert script.main(suspend) == 0
    output = capsys.readouterr().out
    assert "configuración suspension_id" in output and "configuración active" in output
    apply = [*suspend, "--apply", "--actor", "op", "--allow-inmemory", "--plan", _hash(output)]
    assert script.main(apply) == 0

    config = repository.snapshot().tenants["acme"].config
    assert config["active"] is False and config["suspension_id"]
