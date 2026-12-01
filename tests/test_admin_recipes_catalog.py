"""/admin/recipes lists the Published catalog from cloud storage (#8604).

The catalog is ``pages/recipes.json`` read through the storage singleton. A fake
store stands in for it, so nothing reads Blob or the network. The legacy
``data/recipes`` tree is populated with a recipe that must not appear: the page
does not read the filesystem at all.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

import backend.storage
from backend.admin.routes import create_routes
from backend.auth.middleware import require_auth
from backend.data.recipe import Recipe
from backend.storage import PageReadError
from backend.utils import image_revision

TEMPLATES = Path(__file__).resolve().parents[1] / "backend" / "admin" / "templates"


class FakeStore:
    """Serves one catalog body (or raises) for ``pages/recipes.json``."""

    def __init__(self, catalog=None, *, error: Exception | None = None) -> None:
        self._catalog = catalog
        self._error = error
        self.image_revisions: dict[str, dict[int, dict]] = {}

    @staticmethod
    def prefix_scope(prefix: str):
        from contextlib import nullcontext

        return nullcontext()

    def load_page(self, pathname: str):
        assert pathname == "pages/recipes.json"
        if self._error is not None:
            raise self._error
        return self._catalog

    def load_page_verified(self, pathname: str):
        return self.load_page(pathname)

    def read_image_revision_control(self, slug: str):
        versions = self.image_revisions.get(slug, {})
        return versions[max(versions)] if versions else None

    def create_image_revision_control_version(self, slug: str, version: int, body: dict):
        self.image_revisions.setdefault(slug, {})[version] = body


def _get(store: FakeStore, project_root: Path):
    app = FastAPI()
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES))
    app.state.project_root = project_root
    create_routes(app)
    app.dependency_overrides[require_auth] = lambda: {"email": "admin@example.com"}
    with patch.object(backend.storage, "storage", store):
        return TestClient(app).get("/admin/recipes")


def _catalog(*recipes: dict) -> str:
    return json.dumps({"recipes": list(recipes)})


def test_blob_catalog_renders_newest_first_with_public_links(tmp_path: Path) -> None:
    # Filesystem-only content: a legacy pending recipe under data/recipes. It
    # must not appear, because the page reads only the catalog from storage.
    legacy = Recipe(
        recipe_id="legacy-fs",
        slug="legacy-filesystem-muffins",
        title="Legacy Filesystem Muffins",
        concept="legacy",
        description="old",
        ingredients=[],
        instructions=[],
        prep_time_minutes=5,
        cook_time_minutes=10,
    )
    (tmp_path / "data" / "recipes" / "pending").mkdir(parents=True)
    (tmp_path / "data" / "recipes" / "pending" / "legacy-fs.json").write_text(legacy.model_dump_json())

    store = FakeStore(
        _catalog(
            {"slug": "newest-muffins", "title": "Newest Muffins", "category": "Sweet", "episode_id": "2026-W45"},
            {"slug": "older-muffins", "title": "Older Muffins", "category": "Savory", "episode_id": "2026-W44"},
            {"slug": "../bad", "title": "Unsafe Slug"},
            {"slug": "no-title"},
        )
    )
    response = _get(store, tmp_path)

    assert response.status_code == 200
    body = response.text
    assert "Legacy Filesystem Muffins" not in body
    assert "Unsafe Slug" not in body
    assert "Published catalog" in body
    assert body.index("Newest Muffins") < body.index("Older Muffins")
    assert 'href="/admin/recipes/newest-muffins/images"' in body
    assert 'href="/admin/recipes/older-muffins/images"' in body
    assert "Pending" not in body and "Approved" not in body
    assert "status_filter" not in body


@pytest.mark.parametrize(
    "store",
    [
        FakeStore(error=PageReadError("Blob content for 'pages/recipes.json' returned HTTP 500")),
        FakeStore(None),  # absent catalog
        FakeStore("{not json"),
        FakeStore(json.dumps(["not", "a", "dict"])),
        FakeStore(json.dumps({"recipes": "not-a-list"})),
    ],
    ids=["read-failed", "absent", "invalid-json", "top-level-list", "recipes-not-list"],
)
def test_unreadable_or_malformed_catalog_is_503_not_empty_page(store: FakeStore, tmp_path: Path) -> None:
    response = _get(store, tmp_path)

    assert response.status_code == 503
    assert "No published recipes yet" not in response.text


def test_valid_empty_catalog_renders_empty_state(tmp_path: Path) -> None:
    response = _get(FakeStore(_catalog()), tmp_path)

    assert response.status_code == 200
    assert "No published recipes yet" in response.text


def _client(store: FakeStore, project_root: Path) -> TestClient:
    app = FastAPI()
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES))
    app.state.project_root = project_root
    create_routes(app)
    app.dependency_overrides[require_auth] = lambda: {"email": "erik@example.com"}
    patcher = patch.object(backend.storage, "storage", store)
    patcher.start()
    client = TestClient(app)
    client._storage_patcher = patcher  # type: ignore[attr-defined]
    return client


def test_published_recipe_image_page_queues_versioned_request_without_changing_catalog(tmp_path: Path) -> None:
    catalog = _catalog({
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "category": "Sweet",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    })
    store = FakeStore(catalog)
    client = _client(store, tmp_path)
    try:
        page = client.get("/admin/recipes/classic-blueberry-muffins/images")
        assert page.status_code == 200
        assert "Request a new shoot" in page.text
        assert "/blob-images/old/hero.webp" in page.text

        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/request",
            headers={"Origin": "http://testserver"},
            json={"comments": "Keep every muffin seated inside a deep well."},
        )
        assert response.status_code == 200
        assert response.json()["state"] == "requested"
        assert json.loads(store._catalog)["recipes"][0]["image"] == "/blob-images/old/hero.webp"
        saved = store.read_image_revision_control("classic-blueberry-muffins")
        assert image_revision.open_private_text(saved["request"]["comments"]) == (
            "Keep every muffin seated inside a deep well."
        )
        assert saved["request"]["current_hero_url"] == "/blob-images/old/hero.webp"
        assert saved["request"]["requested_by"].startswith("editor-")
        assert "erik@example.com" not in json.dumps(saved)
        assert "Keep every muffin seated inside a deep well." not in json.dumps(saved)
        assert saved["request"]["comments"].startswith("sealed:v2:")
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]


def test_image_revision_request_requires_same_origin(tmp_path: Path) -> None:
    store = FakeStore(_catalog({
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    }))
    client = _client(store, tmp_path)
    try:
        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/request",
            headers={"Origin": "https://evil.example"},
            json={"comments": "bad origin"},
        )
        assert response.status_code == 403
        assert store.read_image_revision_control("classic-blueberry-muffins") is None
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]


def _ready_revision(store: FakeStore, *, blockers=None) -> None:
    image_revision.request_revision(
        store,
        recipe_slug="classic-blueberry-muffins",
        recipe_title="Classic Blueberry Muffins",
        episode_id="2026-W31",
        current_hero_url="/blob-images/old/hero.webp",
        comments="Fix the pan geometry.",
        requested_by="erik@example.com",
    )
    image_revision.claim_generation(store, "classic-blueberry-muffins", worker_id="saga-mini")
    image_revision.record_candidates(store, "classic-blueberry-muffins", [{
        "candidate_id": "candidate-one",
        "url": "https://blob.example/images/candidate-one.png",
        "path": "src/assets/images/revisions/candidate-one.png",
        "sha256": "a" * 64,
        "width": 1536,
        "height": 1024,
        "blockers": list(blockers or []),
    }])


def test_admin_approval_records_decision_but_does_not_change_live_catalog(tmp_path: Path) -> None:
    catalog = _catalog({
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    })
    store = FakeStore(catalog)
    _ready_revision(store)
    client = _client(store, tmp_path)
    try:
        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/decision",
            headers={"Origin": "http://testserver"},
            json={"action": "select", "candidate_id": "candidate-one", "comments": "Correct depth."},
        )
        assert response.status_code == 200
        assert response.json()["state"] == "approved"
        assert json.loads(store._catalog)["recipes"][0]["image"] == "/blob-images/old/hero.webp"
        assert store.read_image_revision_control("classic-blueberry-muffins")["decision"]["candidate_id"] == "candidate-one"
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]


def test_admin_cannot_approve_candidate_with_geometry_blocker(tmp_path: Path) -> None:
    store = FakeStore(_catalog({
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    }))
    _ready_revision(store, blockers=["food_not_seated_in_well"])
    client = _client(store, tmp_path)
    try:
        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/decision",
            headers={"Origin": "http://testserver"},
            json={"action": "select", "candidate_id": "candidate-one", "comments": ""},
        )
        assert response.status_code == 409
        assert "failed correctness" in response.json()["detail"]
        assert store.read_image_revision_control("classic-blueberry-muffins")["state"] == "ready"
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]


def test_admin_rollback_queues_restore_without_mutating_catalog(tmp_path: Path) -> None:
    old_row = {
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    }
    store = FakeStore(_catalog(old_row))
    _ready_revision(store)
    image_revision.decide(
        store,
        "classic-blueberry-muffins",
        action="select",
        candidate_id="candidate-one",
        actor="erik@example.com",
    )
    view = image_revision.begin_publication(
        store,
        "classic-blueberry-muffins",
        actor="saga-mini",
        current_hero_url=old_row["image"],
        target_catalog_url="/blob-images/revisions/candidate-one.webp",
        previous_episode_hero_url="https://blob.example/images/old.png",
        previous_catalog_entry=old_row,
    )
    image_revision.mark_published(
        store,
        "classic-blueberry-muffins",
        expected_job_id=view.request["job_id"],
        proof={"catalog_sha256": "a" * 64, "recipe_page_sha256": "b" * 64},
    )
    live_row = {**old_row, "image": "/blob-images/revisions/candidate-one.webp"}
    store._catalog = _catalog(live_row)
    client = _client(store, tmp_path)
    try:
        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/rollback",
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200
        assert response.json()["state"] == image_revision.ROLLING_BACK
        assert json.loads(store._catalog)["recipes"][0]["image"] == live_row["image"]
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]


def test_admin_finalization_explicitly_keeps_live_hero_and_allows_next_request(
    tmp_path: Path,
) -> None:
    old_row = {
        "slug": "classic-blueberry-muffins",
        "title": "Classic Blueberry Muffins",
        "episode_id": "2026-W31",
        "image": "/blob-images/old/hero.webp",
    }
    store = FakeStore(_catalog(old_row))
    _ready_revision(store)
    image_revision.decide(
        store,
        "classic-blueberry-muffins",
        action="select",
        candidate_id="candidate-one",
        actor="erik@example.com",
    )
    view = image_revision.begin_publication(
        store,
        "classic-blueberry-muffins",
        actor="saga-mini",
        current_hero_url=old_row["image"],
        target_catalog_url="/blob-images/revisions/candidate-one.webp",
        previous_episode_hero_url=None,
        previous_catalog_entry=old_row,
    )
    image_revision.mark_published(
        store,
        "classic-blueberry-muffins",
        expected_job_id=view.request["job_id"],
        proof={"catalog_sha256": "a" * 64, "recipe_page_sha256": "b" * 64},
    )
    live_row = {**old_row, "image": "/blob-images/revisions/candidate-one.webp"}
    store._catalog = _catalog(live_row)
    client = _client(store, tmp_path)
    try:
        response = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/finalize",
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 200
        assert response.json()["state"] == image_revision.FINALIZED
        assert json.loads(store._catalog)["recipes"][0]["image"] == live_row["image"]
        requested = client.post(
            "/admin/recipes/classic-blueberry-muffins/images/request",
            headers={"Origin": "http://testserver"},
            json={"comments": "Try another composition."},
        )
        assert requested.status_code == 200
        assert requested.json()["state"] == image_revision.REQUESTED
    finally:
        client._storage_patcher.stop()  # type: ignore[attr-defined]
