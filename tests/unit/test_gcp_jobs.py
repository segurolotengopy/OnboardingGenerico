"""Trabajos por lotes de Google: purga, barrido de retención y vencimiento."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from offboarding_support import suspend

from onboarding_generico.application import StartSession, StartSessionCommand
from onboarding_generico.application.purge_tenant_data import PurgeTenantData
from onboarding_generico.application.tenant_state import OFFBOARDING_SCOPE
from onboarding_generico.container import Container, provision_demo_tenant
from onboarding_generico.domain.enums import SessionState
from onboarding_generico.domain.value_objects import SessionId, TenantId, utc_now
from onboarding_generico.errors import OnboardingError, ValidationError
from onboarding_generico.handlers.gcp import entrypoints as gcp
from onboarding_generico.handlers.gcp import jobs


@pytest.fixture(autouse=True)
def _inject_container(container: Container, tenant: TenantId) -> Iterator[None]:
    gcp.reset_container(container)
    provision_demo_tenant(container, tenant, principal="svc-gdpr")
    yield
    gcp.reset_container(None)


def _session(container: Container, tenant: TenantId, state: SessionState) -> SessionId:
    started = StartSession(container).execute(
        StartSessionCommand(
            tenant_id=tenant.value,
            subject_ref="subj-secreto",
            country="MX",
            document_type="INE_2019",
            principal="svc-gdpr",
        )
    )
    session_id = SessionId(started.session_id)
    current = container.sessions.get(tenant, session_id)
    past = utc_now() - timedelta(days=30)
    container.sessions.save(
        replace(
            current, state=state, created_at=past, expires_at=past, version=current.version + 1
        ),
        expected_version=current.version,
    )
    return session_id


def _state(container: Container, tenant: TenantId, session_id: SessionId) -> SessionState:
    return container.sessions.get(tenant, session_id).state


def test_the_retention_sweep_goes_on_after_a_tenant_fails(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant, SessionState.EXPIRED)
    monkeypatch.setenv("OG_TENANT_IDS", f"sinpermiso,{tenant.value}")

    assert jobs.main(["retention-sweep"]) == 1

    assert _state(container, tenant, session_id) is SessionState.PURGED


def test_the_retention_sweep_succeeds_and_leaves_live_sessions(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    expired = _session(container, tenant, SessionState.EXPIRED)
    live = _session(container, tenant, SessionState.CREATED)
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)

    assert jobs.main(["retention-sweep"]) == 0

    assert _state(container, tenant, expired) is SessionState.PURGED
    assert _state(container, tenant, live) is SessionState.CREATED


def test_the_expiry_job_exits_with_the_result(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant, SessionState.CREATED)
    monkeypatch.setenv("OG_TENANT_IDS", f"sinpermiso,{tenant.value}")
    assert jobs.main(["expire"]) == 1
    assert _state(container, tenant, session_id) is SessionState.EXPIRED
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    assert jobs.main(["expire"]) == 0


@pytest.mark.parametrize("job", ["expire", "retention-sweep"])
def test_a_sweep_without_tenants_fails(job: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OG_TENANT_IDS", raising=False)
    assert jobs.main([job]) == 1


def test_a_purge_of_one_session_touches_no_other(container: Container, tenant: TenantId) -> None:
    target = _session(container, tenant, SessionState.EXPIRED)
    other = _session(container, tenant, SessionState.EXPIRED)

    assert jobs.main(["purge", "--tenant-id", tenant.value, "--session-id", target.value]) == 0

    assert _state(container, tenant, target) is SessionState.PURGED
    assert _state(container, tenant, other) is SessionState.EXPIRED


@pytest.mark.parametrize("session_id", ["", None, 0])
def test_an_empty_session_id_never_starts_a_sweep(
    session_id: Any, container: Container, tenant: TenantId
) -> None:
    other = _session(container, tenant, SessionState.EXPIRED)
    with pytest.raises(ValidationError):
        gcp.purge_job({"tenant_id": tenant.value, "session_id": session_id})
    assert jobs.main(["purge", "--tenant-id", tenant.value, "--session-id", ""]) == 1
    assert _state(container, tenant, other) is SessionState.EXPIRED


@pytest.mark.parametrize("flag", ["shred_tenant_key", "dry_run"])
def test_a_purge_flag_must_be_a_real_boolean(flag: str, tenant: TenantId) -> None:
    with pytest.raises(ValidationError):
        gcp.purge_job({"tenant_id": tenant.value, flag: "false"})


def test_a_purge_that_leaves_sessions_behind_fails(
    monkeypatch: pytest.MonkeyPatch, tenant: TenantId
) -> None:
    class _Result:
        sessions_purged: tuple[str, ...] = ()
        objects_deleted = 0
        key_shredded = False

        def as_dict(self) -> dict[str, Any]:
            return {"failed": ["s-1"]}

    monkeypatch.setattr(PurgeTenantData, "execute", lambda self, command: _Result())
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    assert jobs.main(["purge", "--tenant-id", tenant.value]) == 1
    assert jobs.main(["retention-sweep"]) == 1


@pytest.mark.parametrize("argv", [[], ["purge"], ["otro"]])
def test_an_incomplete_command_does_nothing(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.main(argv)
    assert caught.value.code != 0


@pytest.mark.parametrize(
    "argv",
    [
        ["expire", "valor-secreto"],
        ["purge", "--tenant-id", "acme", "--otro=valor-secreto"],
        ["valor-secreto"],
    ],
)
def test_the_arguments_of_a_bad_command_are_not_printed(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.main(argv)
    assert caught.value.code == 2
    captured = capsys.readouterr()
    assert "valor-secreto" not in captured.out + captured.err


def test_a_file_kept_by_law_does_not_fail_the_purge_jobs(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant, SessionState.RETAINED)
    monkeypatch.setenv("OG_TENANT_IDS", tenant.value)
    command = ["purge", "--tenant-id", tenant.value, "--session-id", session_id.value]

    # Conservar por ley no es un error: ni el pedido ni el barrido deben reintentarse.
    assert jobs.main(command) == 0
    assert jobs.main(["retention-sweep"]) == 0

    outcome = gcp.purge_job({"tenant_id": tenant.value, "session_id": session_id.value})
    assert outcome["failed"] == []
    assert [r["session_id"] for r in outcome["retained"]] == [session_id.value]
    assert _state(container, tenant, session_id) is SessionState.BLOCKED


def test_a_retained_file_with_biometrics_left_behind_fails_the_purge_job(
    monkeypatch: pytest.MonkeyPatch, container: Container, tenant: TenantId
) -> None:
    session_id = _session(container, tenant, SessionState.RETAINED)

    def _down(*args: Any) -> int:
        raise OnboardingError("caído")

    monkeypatch.setattr(type(container.storage), "delete_session_slot", _down)

    command = ["purge", "--tenant-id", tenant.value, "--session-id", session_id.value]
    assert jobs.main(command) == 1


def test_the_offboarding_is_asked_from_the_command_line_only_when_suspended(
    container: Container, tenant: TenantId
) -> None:
    command = ["purge", "--tenant-id", tenant.value, "--shred-tenant-key"]
    container.config.register_tenant(tenant)  # type: ignore[attr-defined]

    assert jobs.main(command) == 1
    suspend(container, tenant)
    assert jobs.main(command) == 0

    record = container.idempotency.result_for(tenant, OFFBOARDING_SCOPE, tenant.value)
    assert record is not None and record["status"] == "pending"
    assert not container.keys.is_shredded(tenant)
