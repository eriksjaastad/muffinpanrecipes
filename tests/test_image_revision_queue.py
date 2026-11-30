from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from backend.utils import image_revision
from scripts import image_revision_queue
from tests.test_historical_image_revision import Store


class UploadStore(Store):
    def __init__(self):
        super().__init__()
        self.uploads = {}

    def save_image(self, path, body):
        self.uploads[path] = body
        return f"https://blob.example/images/{path.split('images/', 1)[1]}"


def _job(store):
    view = image_revision.request_revision(
        store,
        recipe_slug="classic-blueberry-muffins",
        recipe_title="Classic Blueberry Muffins",
        episode_id="2026-W31",
        current_hero_url="/blob-images/old/hero.webp",
        comments="Keep the muffins inside deep wells.",
        requested_by="erik@example.com",
    )
    catalog = [{
        "slug": view.recipe_slug,
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
        "description": "A plain blueberry muffin.",
        "ingredients": [{"item": "blueberries", "amount": "1 cup"}],
        "instructions": ["Bake in a standard muffin pan."],
        "yield": "12 muffins",
    }]
    return view, catalog


def test_next_job_and_prompt_include_recipe_truth_and_editor_direction():
    store = UploadStore()
    view, catalog = _job(store)
    job = image_revision_queue.next_job(catalog, store)
    assert job["job_id"] == view.request["job_id"]
    prompt = image_revision_queue.generation_prompt(job)
    assert "blueberries" in prompt
    assert "Keep the muffins inside deep wells" in prompt
    assert "rim must visibly overlap the lower food body" in prompt


def test_ingest_uploads_versioned_candidate_and_preserves_blockers(tmp_path: Path):
    store = UploadStore()
    view, _catalog = _job(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    image_path = tmp_path / "candidate.png"
    Image.new("RGB", (1024, 1024), "blue").save(image_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "recipe_slug": view.recipe_slug,
        "job_id": view.request["job_id"],
        "candidates": [{"file": str(image_path), "blockers": ["food_not_seated_in_well"]}],
    }))

    ready = image_revision_queue.ingest_candidates(
        view.recipe_slug, view.request["job_id"], manifest, store,
    )
    assert ready.state == image_revision.READY
    assert ready.candidates[0]["blockers"] == ["food_not_seated_in_well"]
    assert f"/{view.request['job_id']}/" in ready.candidates[0]["path"]
    assert len(store.uploads) == 1


def test_next_job_skips_non_requested_state():
    store = UploadStore()
    view, catalog = _job(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    assert image_revision_queue.next_job(catalog, store) is None


def test_malformed_later_candidate_performs_zero_uploads(tmp_path: Path):
    store = UploadStore()
    view, _catalog = _job(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    image_path = tmp_path / "candidate.png"
    Image.new("RGB", (1024, 1024), "blue").save(image_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "recipe_slug": view.recipe_slug,
        "job_id": view.request["job_id"],
        "candidates": [
            {"file": str(image_path), "blockers": []},
            {"file": str(image_path), "blockers": [7]},
        ],
    }))

    with pytest.raises(RuntimeError, match="bounded string list"):
        image_revision_queue.ingest_candidates(
            view.recipe_slug, view.request["job_id"], manifest, store,
        )
    assert store.uploads == {}


def test_duplicate_candidate_content_performs_zero_uploads(tmp_path: Path):
    store = UploadStore()
    view, _catalog = _job(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    first = tmp_path / "first.png"
    second = tmp_path / "second.png"
    Image.new("RGB", (1024, 1024), "blue").save(first)
    second.write_bytes(first.read_bytes())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "recipe_slug": view.recipe_slug,
        "job_id": view.request["job_id"],
        "candidates": [
            {"file": str(first), "blockers": []},
            {"file": str(second), "blockers": []},
        ],
    }))

    with pytest.raises(RuntimeError, match="duplicate image content"):
        image_revision_queue.ingest_candidates(
            view.recipe_slug, view.request["job_id"], manifest, store,
        )
    assert store.uploads == {}


def test_stale_ingest_performs_zero_uploads(tmp_path: Path):
    store = UploadStore()
    view, _catalog = _job(store)
    image_path = tmp_path / "candidate.png"
    Image.new("RGB", (1024, 1024), "blue").save(image_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "recipe_slug": view.recipe_slug,
        "job_id": view.request["job_id"],
        "candidates": [{"file": str(image_path), "blockers": []}],
    }))

    with pytest.raises(RuntimeError, match="current generating job"):
        image_revision_queue.ingest_candidates(
            view.recipe_slug, view.request["job_id"], manifest, store,
        )
    assert store.uploads == {}


def test_failed_ready_notification_is_persisted_and_retryable(tmp_path: Path):
    store = UploadStore()
    view, _catalog = _job(store)
    image_revision.claim_generation(
        store, view.recipe_slug, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    image_path = tmp_path / "candidate.png"
    Image.new("RGB", (1024, 1024), "blue").save(image_path)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "recipe_slug": view.recipe_slug,
        "job_id": view.request["job_id"],
        "candidates": [{"file": str(image_path), "blockers": []}],
    }))

    with pytest.raises(RuntimeError, match="notification failed"):
        image_revision_queue.ingest_candidates(
            view.recipe_slug,
            view.request["job_id"],
            manifest,
            store,
            notifier=lambda *_args: False,
        )
    failed = image_revision.read_view(store, view.recipe_slug)
    assert failed.state == image_revision.READY
    assert failed.notification["status"] == "failed"
    assert failed.notification["attempts"] == 1

    sent = image_revision_queue.retry_notification(
        view.recipe_slug,
        view.request["job_id"],
        store,
        notifier=lambda *_args: True,
    )
    assert sent.notification["status"] == "sent"
    assert sent.notification["attempts"] == 2
    assert len(store.uploads) == 1
