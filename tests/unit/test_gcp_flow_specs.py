"""Specs publicadas en Firestore, leídas como `PublishedSpec`."""

from __future__ import annotations

import json
from typing import Any

import pytest
from gcp_firestore_fake import FakeFirestore

from onboarding_generico.adapters.gcp import persistence
from onboarding_generico.composer.spec import FlowSpec
from onboarding_generico.composer.spec_loading import load_published_specs
from onboarding_generico.config import Settings
from onboarding_generico.errors import IntegrityError
from onboarding_generico.ports.provisioning import PublishedSpec


@pytest.fixture()
def db(monkeypatch: pytest.MonkeyPatch) -> FakeFirestore:
    fake = FakeFirestore()
    monkeypatch.setattr(persistence, "firestore_client", lambda *a: fake)
    return fake


@pytest.fixture()
def repo(db: FakeFirestore) -> persistence.FirestoreFlowSpecRepository:
    return persistence.FirestoreFlowSpecRepository(Settings())


def test_published_entries_load_and_feed_the_registry(
    repo: persistence.FirestoreFlowSpecRepository, flow_spec_document: dict[str, Any]
) -> None:
    content_hash = repo.publish(flow_spec_document)
    spec = FlowSpec.parse(flow_spec_document)

    (entry,) = tuple(repo.published())

    assert isinstance(entry, PublishedSpec)
    assert (entry.key, entry.version) == (spec.key, spec.version)
    declared = flow_spec_document["resolution"]
    assert entry.resolution == {
        name: declared[name] for name in ("countries", "document_types", "tiers")
    }
    assert FlowSpec.parse(entry.load()).content_hash == content_hash
    assert repo.list_all() == (flow_spec_document,)
    resolved = load_published_specs(repo.published()).resolve(
        tenant_id=spec.tenant,
        country=spec.resolution.countries[0],
        document_type=spec.resolution.document_types[0],
        tier=spec.resolution.tiers[0],
    )
    assert resolved.spec.content_hash == content_hash


def test_a_tampered_document_is_not_served(
    repo: persistence.FirestoreFlowSpecRepository,
    db: FakeFirestore,
    flow_spec_document: dict[str, Any],
) -> None:
    repo.publish(flow_spec_document)
    (stored,) = db.docs.values()
    stored["content_hash"] = "sha256:" + "0" * 64
    (entry,) = tuple(repo.published())
    with pytest.raises(IntegrityError):
        entry.load()


def test_get_version_does_not_serve_a_tampered_document(
    repo: persistence.FirestoreFlowSpecRepository,
    db: FakeFirestore,
    flow_spec_document: dict[str, Any],
) -> None:
    repo.publish(flow_spec_document)
    spec = FlowSpec.parse(flow_spec_document)
    assert repo.get_version(spec.key, spec.version) == flow_spec_document
    (stored,) = db.docs.values()
    document = json.loads(stored["document"])
    document["resolution"]["priority"] += 1
    stored["document"] = json.dumps(document)
    with pytest.raises(IntegrityError):
        repo.get_version(spec.key, spec.version)
