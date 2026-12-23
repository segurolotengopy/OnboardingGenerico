"""Mutex e idempotencia de Google con un Firestore falso que respeta la concurrencia."""

from __future__ import annotations

from typing import Any

import pytest
from gcp_firestore_tx_fake import TransactionalFirestore

from onboarding_generico.adapters.gcp import persistence
from onboarding_generico.config import Settings
from onboarding_generico.domain.value_objects import TenantId
from onboarding_generico.errors import LockAcquisitionError

ACME = TenantId("acme")
PATH = "tenants/acme/locks/purge"


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> TransactionalFirestore:
    fake = TransactionalFirestore()
    monkeypatch.setattr(persistence, "firestore_client", lambda *a: fake)
    monkeypatch.setattr(
        persistence, "firestore_transactional", lambda fn: lambda tx: fake.run(fn, tx)
    )
    return fake


@pytest.fixture()
def lock(db: TransactionalFirestore) -> persistence.FirestoreMutexLock:
    return persistence.FirestoreMutexLock(Settings())


def test_only_the_holder_releases(lock: persistence.FirestoreMutexLock) -> None:
    token = lock.acquire(ACME, "purge", ttl_seconds=60)
    assert lock.is_held(ACME, "purge")
    with pytest.raises(LockAcquisitionError):
        lock.acquire(ACME, "purge")
    assert lock.release(ACME, "purge", "otro-token") is False
    assert lock.is_held(ACME, "purge")
    assert lock.release(ACME, "purge", token) is True
    assert not lock.is_held(ACME, "purge")
    assert lock.release(ACME, "purge", token) is False


def test_an_expired_lock_is_taken_with_a_new_token(
    lock: persistence.FirestoreMutexLock, db: TransactionalFirestore
) -> None:
    first = lock.acquire(ACME, "purge")
    db.docs[PATH]["expires_at"] = 0
    assert not lock.is_held(ACME, "purge")
    second = lock.acquire(ACME, "purge")
    assert second != first
    assert lock.release(ACME, "purge", first) is False
    assert lock.is_held(ACME, "purge")


def test_of_two_simultaneous_acquisitions_only_one_wins(
    lock: persistence.FirestoreMutexLock, db: TransactionalFirestore
) -> None:
    winners: list[str] = []
    db.before_commit = lambda: winners.append(lock.acquire(ACME, "purge"))
    with pytest.raises(LockAcquisitionError):
        lock.acquire(ACME, "purge")
    assert [db.docs[PATH]["fence_token"]] == winners


def test_a_stale_release_cannot_remove_the_next_holder(
    lock: persistence.FirestoreMutexLock, db: TransactionalFirestore
) -> None:
    first = lock.acquire(ACME, "purge")
    second: list[str] = []

    def takeover() -> None:
        db.docs[PATH]["expires_at"] = 0
        second.append(lock.acquire(ACME, "purge"))

    db.before_commit = takeover
    assert lock.release(ACME, "purge", first) is False
    assert [db.docs[PATH]["fence_token"]] == second


def test_persistent_contention_is_a_lock_error(
    lock: persistence.FirestoreMutexLock, db: TransactionalFirestore
) -> None:
    db.always_abort = True
    with pytest.raises(LockAcquisitionError):
        lock.acquire(ACME, "purge")
    assert db.docs == {}


def test_reserve_is_false_only_when_the_key_exists(db: TransactionalFirestore) -> None:
    store = persistence.FirestoreIdempotencyStore(Settings())
    assert store.reserve(ACME, "session", "k") is True
    assert store.reserve(ACME, "session", "k") is False


def test_reserve_propagates_any_other_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Denied:
        def create(self, data: dict[str, Any]) -> None:
            raise PermissionError("denegado")

    store = persistence.FirestoreIdempotencyStore(Settings())
    monkeypatch.setattr(type(store), "_document", lambda self, *a: _Denied())
    with pytest.raises(PermissionError):
        store.reserve(ACME, "session", "k")
