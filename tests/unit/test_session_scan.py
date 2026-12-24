"""Recorrido acotado con cursor: cobertura en varias corridas, cortes y cursores dañados."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from onboarding_generico.application import session_scan
from onboarding_generico.application.session_scan import CURSOR_SCOPE, SessionScan
from onboarding_generico.container import Container
from onboarding_generico.domain.enums import DocumentType, SessionState
from onboarding_generico.domain.session import OnboardingSession
from onboarding_generico.domain.value_objects import FlowSpecRef, SessionId, SubjectRef, TenantId

STATE = SessionState.EXPIRED


@pytest.fixture(autouse=True)
def _small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_scan, "SCAN_PAGE", 2)


def _add(container: Container, tenant: TenantId, count: int) -> list[str]:
    ids = []
    for number in range(1, count + 1):
        session_id = SessionId(f"{number:032x}")
        container.sessions.save(
            OnboardingSession(
                session_id=session_id,
                tenant_id=tenant,
                subject=SubjectRef("titular-1"),
                country="MX",
                document_type=DocumentType.INE_2019,
                tier="standard",
                spec_ref=FlowSpecRef("flujo", "1.0.0", "sha256:" + "0" * 64),
                state=STATE,
                version=1,
                created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=number),
            )
        )
        ids.append(session_id.value)
    return ids


def _run(container: Container, tenant: TenantId, **options: Any) -> tuple[list[str], SessionScan]:
    scan = SessionScan(container, tenant, "prueba", save=options.pop("save", True))
    options.setdefault("read_limit", 5)
    return [s.session_id.value for s in scan.walk(STATE, **options)], scan


def _cursor(container: Container, tenant: TenantId) -> Any:
    return container.idempotency.result_for(tenant, CURSOR_SCOPE, f"prueba-{STATE}")


@pytest.mark.parametrize("count", [0, 1, 4, 5])
def test_within_the_limit_every_run_sees_everything(
    container: Container, tenant: TenantId, count: int
) -> None:
    ids = _add(container, tenant, count)
    for _ in range(3):
        assert sorted(_run(container, tenant)[0]) == ids


def test_over_the_limit_everything_is_covered_in_several_runs(
    container: Container, tenant: TenantId
) -> None:
    ids = _add(container, tenant, 12)
    runs = [_run(container, tenant) for _ in range(5)]

    assert runs[0][0] == ids[:5] and runs[0][1].reads_capped
    assert runs[1][0] == ids[5:10]
    # Llega al final y da la vuelta sin repetir nada dentro de la corrida.
    assert runs[2][0] == [*ids[10:], *ids[:3]]
    assert all(len(set(found)) == len(found) for found, _ in runs)
    assert set().union(*(found for found, _ in runs[:3])) == set(ids)


def test_a_cut_in_the_middle_of_a_page_repeats_that_page(
    container: Container, tenant: TenantId
) -> None:
    ids = _add(container, tenant, 6)
    walk = SessionScan(container, tenant, "prueba").walk(STATE, read_limit=10)
    assert [next(walk).session_id.value for _ in range(4)] == ids[:4]
    walk.close()  # la cuarta se entregó, pero nunca se confirmó que se procesara

    assert _run(container, tenant, read_limit=10)[0][:2] == ids[2:4]


def test_the_take_limit_stops_and_continues_later(container: Container, tenant: TenantId) -> None:
    ids = _add(container, tenant, 5)
    found, scan = _run(container, tenant, read_limit=10, take_limit=3)
    assert found == ids[:3] and scan.takes_capped and not scan.reads_capped
    assert _run(container, tenant, read_limit=10, take_limit=3)[0] == [*ids[3:], ids[0]]


@pytest.mark.parametrize(
    "record",
    [
        {},
        {"after": "texto"},
        {"after": {"created_at": "ayer", "session_id": "0" * 32}},
        {"after": {"created_at": "2026-01-01T00:00:00", "session_id": "0" * 32}},
        {"after": {"created_at": 7, "session_id": "0" * 32}},
        {"after": {"created_at": "2026-01-01T00:00:00+00:00", "session_id": "x"}},
        {"after": {"created_at": "2999-01-01T00:00:00+00:00", "session_id": "0" * 32}},
    ],
)
def test_an_unreadable_or_future_cursor_starts_again(
    container: Container, tenant: TenantId, record: dict[str, Any]
) -> None:
    ids = _add(container, tenant, 3)
    container.idempotency.record_result(tenant, CURSOR_SCOPE, f"prueba-{STATE}", record)

    assert _run(container, tenant)[0] == ids
    assert _run(container, tenant)[0] == ids


def test_a_run_that_saves_nothing_does_not_move_the_cursor(
    container: Container, tenant: TenantId
) -> None:
    ids = _add(container, tenant, 12)
    assert _run(container, tenant, save=False)[0] == ids[:5]
    assert _cursor(container, tenant) is None

    _run(container, tenant)
    stored = _cursor(container, tenant)
    assert _run(container, tenant, save=False)[0] == ids[5:10]
    assert _cursor(container, tenant) == stored


def test_rejecting_every_session_still_terminates(container: Container, tenant: TenantId) -> None:
    _add(container, tenant, 12)
    for _ in range(4):
        found, scan = _run(container, tenant, keep=lambda session: False)
        assert found == [] and scan.read <= 5
    found, scan = _run(container, tenant, read_limit=100, keep=lambda session: False)
    assert found == [] and scan.read == 12
