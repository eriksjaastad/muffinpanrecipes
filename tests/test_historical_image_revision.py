from __future__ import annotations

import copy
import os
import subprocess
import sys

import pytest
from cryptography.fernet import Fernet

from backend.storage import PhotoControlConflict
from backend.utils import image_revision


class Store:
    def __init__(self):
        self.versions: dict[str, dict[int, dict]] = {}
        self.catalog_versions: dict[int, dict] = {}

    def read_image_revision_control(self, slug):
        versions = self.versions.get(slug, {})
        return copy.deepcopy(versions[max(versions)]) if versions else None

    def create_image_revision_control_version(self, slug, version, body):
        versions = self.versions.setdefault(slug, {})
        if version in versions:
            raise PhotoControlConflict("lost CAS")
        if version > 1 and version - 1 not in versions:
            raise PhotoControlConflict("missing predecessor")
        versions[version] = copy.deepcopy(body)

    def read_catalog_publication_control(self):
        return (
            copy.deepcopy(self.catalog_versions[max(self.catalog_versions)])
            if self.catalog_versions else None
        )

    def create_catalog_publication_control_version(self, version, body):
        if version in self.catalog_versions:
            raise PhotoControlConflict("lost catalog CAS")
        if version > 1 and version - 1 not in self.catalog_versions:
            raise PhotoControlConflict("missing catalog predecessor")
        self.catalog_versions[version] = copy.deepcopy(body)


def candidate(candidate_id="one", blockers=None):
    return {
        "candidate_id": candidate_id,
        "url": f"https://blob.example/images/{candidate_id}.png",
        "path": f"src/assets/images/revisions/{candidate_id}.png",
        "sha256": "a" * 64,
        "width": 1536,
        "height": 1024,
        "blockers": list(blockers or []),
    }


def requested(store):
    return image_revision.request_revision(
        store,
        recipe_slug="classic-blueberry-muffins",
        recipe_title="Classic Blueberry Muffins",
        episode_id="2026-W31",
        current_hero_url="https://blob.example/images/old.png",
        comments="Keep every muffin seated below the pan rim.",
        requested_by="erik@example.com",
    )


def test_request_claim_generate_and_approve_one_passing_candidate():
    store = Store()
    first = requested(store)
    assert first.state == image_revision.REQUESTED
    assert first.version == 1
    assert first.request["comments"].startswith("sealed:v2:")
    assert "pan rim" not in first.request["comments"]
    assert image_revision.open_private_text(first.request["comments"]) == (
        "Keep every muffin seated below the pan rim."
    )

    claimed = image_revision.claim_generation(store, first.recipe_slug, worker_id="saga-mini")
    assert claimed.state == image_revision.GENERATING

    ready = image_revision.record_candidates(store, first.recipe_slug, [candidate("one"), candidate("two")])
    assert ready.state == image_revision.READY
    assert len(ready.candidates) == 2

    approved = image_revision.decide(
        store, first.recipe_slug, action="select", candidate_id="two",
        actor="erik@example.com", comments="This one has the right pan depth.",
    )
    assert approved.state == image_revision.APPROVED
    assert approved.decision["candidate_id"] == "two"
    assert approved.decision["comments"].startswith("sealed:v2:")
    assert "pan depth" not in approved.decision["comments"]
    assert image_revision.open_private_text(approved.decision["comments"]) == (
        "This one has the right pan depth."
    )
    assert [body["state"] for body in store.versions[first.recipe_slug].values()] == [
        image_revision.REQUESTED,
        image_revision.GENERATING,
        image_revision.READY,
        image_revision.APPROVED,
    ]


def test_candidate_with_physical_blocker_cannot_be_approved():
    store = Store()
    view = requested(store)
    image_revision.claim_generation(store, view.recipe_slug, worker_id="saga-mini")
    image_revision.record_candidates(
        store, view.recipe_slug,
        [candidate(blockers=["food_not_seated_in_well", "implausible_air_cavity"])],
    )

    with pytest.raises(image_revision.ImageRevisionError, match="failed correctness"):
        image_revision.decide(
            store, view.recipe_slug, action="select", candidate_id="one", actor="erik@example.com"
        )


def test_new_request_preserves_history_and_refuses_while_worker_is_active():
    store = Store()
    view = requested(store)
    image_revision.claim_generation(store, view.recipe_slug, worker_id="saga-mini")
    with pytest.raises(image_revision.ImageRevisionError, match="currently generating"):
        requested(store)


def test_rejected_set_can_be_replaced_by_a_commented_request():
    store = Store()
    view = requested(store)
    image_revision.claim_generation(store, view.recipe_slug, worker_id="saga-mini")
    image_revision.record_candidates(store, view.recipe_slug, [candidate()])
    image_revision.decide(
        store, view.recipe_slug, action="reject", actor="erik@example.com",
        comments="The muffins are floating above the wells.",
    )
    replacement = requested(store)
    assert replacement.state == image_revision.REQUESTED
    assert replacement.version == 5
    assert replacement.request["job_id"] != view.request["job_id"]
    assert replacement.notification is None


def test_comments_and_candidate_sets_are_bounded():
    store = Store()
    with pytest.raises(image_revision.ImageRevisionError, match="at most"):
        image_revision.request_revision(
            store,
            recipe_slug="classic-blueberry-muffins",
            recipe_title="Classic Blueberry Muffins",
            episode_id="2026-W31",
            current_hero_url="https://blob.example/images/old.png",
            comments="x" * (image_revision.MAX_COMMENTS + 1),
            requested_by="erik@example.com",
        )

    view = requested(store)
    image_revision.claim_generation(store, view.recipe_slug, worker_id="saga-mini")
    with pytest.raises(image_revision.ImageRevisionError, match="invalid"):
        image_revision.record_candidates(
            store, view.recipe_slug,
            [candidate(str(index)) for index in range(image_revision.MAX_CANDIDATES + 1)],
        )


def test_candidate_hash_helper_is_stable():
    assert image_revision.candidate_sha256(b"pixels") == image_revision.candidate_sha256(b"pixels")
    assert image_revision.candidate_sha256(b"pixels") != image_revision.candidate_sha256(b"other")


def test_comment_keyring_survives_jwt_and_encryption_key_rotation(monkeypatch):
    old_key = Fernet.generate_key().decode("ascii")
    new_key = Fernet.generate_key().decode("ascii")
    monkeypatch.setenv("IMAGE_REVISION_ENCRYPTION_KEYS", old_key)
    monkeypatch.setenv("JWT_SECRET", "old-session-secret")
    sealed = image_revision.seal_private_text("Keep the muffin inside the well.")

    monkeypatch.setenv("IMAGE_REVISION_ENCRYPTION_KEYS", f"{new_key},{old_key}")
    monkeypatch.setenv("JWT_SECRET", "rotated-session-secret")
    assert image_revision.open_private_text(sealed) == "Keep the muffin inside the well."
    assert image_revision.seal_private_text("new note") != sealed


def test_comment_keyring_requires_dedicated_key_on_vercel_even_with_local_dev():
    environment = os.environ.copy()
    environment.pop("IMAGE_REVISION_ENCRYPTION_KEYS", None)
    environment["VERCEL_ENV"] = "production"
    environment["LOCAL_DEV"] = "true"

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from backend.config import config;"
                "assert config.is_vercel and config.is_local_dev;"
                "from backend.utils.image_revision import seal_private_text;"
                "seal_private_text('Never use the deterministic key on Vercel.')"
            ),
        ],
        env=environment,
        timeout=10,
        capture_output=True,
        text=True,
        check=False,
    )
    assert probe.returncode != 0
    assert "IMAGE_REVISION_ENCRYPTION_KEYS is required in production" in probe.stderr


def test_worker_claim_and_completion_are_bound_to_exact_job_id():
    store = Store()
    view = requested(store)
    with pytest.raises(image_revision.ImageRevisionConflict, match="newer"):
        image_revision.claim_generation(
            store, view.recipe_slug, worker_id="saga-mini", expected_job_id="stale-job"
        )
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"]
    )
    with pytest.raises(image_revision.ImageRevisionConflict, match="newer"):
        image_revision.record_candidates(
            store, view.recipe_slug, [candidate()], expected_job_id="stale-job"
        )


def test_generation_failure_is_bounded_and_allows_a_new_request():
    store = Store()
    view = requested(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"]
    )
    failed = image_revision.record_failure(
        store, view.recipe_slug, expected_job_id=view.request["job_id"], error_code="provider_timeout"
    )
    assert failed.state == image_revision.FAILED
    assert failed.request["failure_code"] == "provider_timeout"
    assert requested(store).state == image_revision.REQUESTED
