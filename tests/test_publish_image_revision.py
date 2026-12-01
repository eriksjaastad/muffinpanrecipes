from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.admin import episode_routes
from backend.publishing import episode_renderer
from backend.publishing.static_renderer import SITE_BASE, render_home
from backend.utils import catalog_publication, image_revision
from scripts import publish_image_revision
from tests.test_historical_image_revision import Store, candidate


SLUG = "classic-blueberry-muffins"
OLD = "/blob-images/old/hero.webp"


def catalog_row(*, episode_id: str = "") -> dict:
    return {
        "slug": SLUG,
        "title": "Classic Blueberry Muffins",
        "episode_id": episode_id,
        "recipe_id": "blueberry",
        "category": "Sweet",
        "cuisine": "American",
        "image": OLD,
        "image_width": 1200,
        "image_height": 675,
        "description": "A plain blueberry muffin.",
        "prep": "15 mins",
        "cook": "20 mins",
        "yield": "12 servings",
        "ingredients": ["1 cup blueberries", "2 cups flour"],
        "instructions": ["Mix the batter.", "Bake until done."],
    }


_LIVE_STORE: list = []


class _LiveStorage:
    """Reader routes read whichever PublicationStore the test built last."""

    def __getattr__(self, name):
        return getattr(_LIVE_STORE[-1], name)


@pytest.fixture(autouse=True)
def live_reader_routes(monkeypatch):
    """Serve the publisher's reader-proof fetches through the real reader routes."""
    monkeypatch.setattr(episode_routes, "storage", _LiveStorage())
    app = FastAPI()
    app.include_router(episode_routes.router)
    client = TestClient(app)
    monkeypatch.setattr(
        publish_image_revision,
        "_fetch_reader",
        lambda url: client.get(url.removeprefix(SITE_BASE)).text,
    )


class PublicationStore(Store):
    def __init__(self, *, episode_id: str = ""):
        super().__init__()
        _LIVE_STORE.append(self)
        self.pages = {
            "pages/recipes.json": json.dumps({"recipes": [catalog_row(episode_id=episode_id)]}),
        }
        self.episodes = {}
        if episode_id:
            self.episodes[episode_id] = {
                "episode_id": episode_id,
                "concept": "Classic Blueberry Muffins",
                "recipe_id": "blueberry",
                "hero_image_url": "https://blob.example/images/old.png",
                "image_urls": ["https://blob.example/images/old.png"],
                "stages": {
                    "monday": {"status": "complete", "recipe_data": {
                        "title": "Classic Blueberry Muffins",
                        "description": "A plain blueberry muffin.",
                        "category": "Sweet",
                        "cuisine": "American",
                        "prep_time": 15,
                        "cook_time": 20,
                        "servings": 12,
                        "ingredients": ["1 cup blueberries", "2 cups flour"],
                        "instructions": ["Mix the batter.", "Bake until done."],
                    }},
                    "sunday": {"status": "complete"},
                },
            }
        self.available_images = {candidate()["path"]}

    def load_page(self, path):
        return self.pages.get(path)

    def load_page_verified(self, path):
        return self.pages.get(path)

    def save_page(self, path, body):
        self.pages[path] = body
        return f"/{path}"

    def load_episode_verified(self, episode_id):
        return copy.deepcopy(self.episodes.get(episode_id))

    def load_episode_strict(self, episode_id):
        return copy.deepcopy(self.episodes.get(episode_id))

    def save_episode(self, episode_id, body):
        self.episodes[episode_id] = copy.deepcopy(body)

    def image_exists(self, path):
        return path in self.available_images

    def image_variants_available(self, _path):
        return False

    def jpeg_fallback_available(self, _path):
        return False


class FailOnceStore(PublicationStore):
    def __init__(self):
        super().__init__()
        self.failed = False

    def save_page(self, path, body):
        if path.endswith(f"recipes/{SLUG}/index.html") and not self.failed:
            self.failed = True
            raise OSError("simulated page write interruption")
        return super().save_page(path, body)


def approve(store: PublicationStore, *, episode_id: str = ""):
    view = image_revision.request_revision(
        store,
        recipe_slug=SLUG,
        recipe_title="Classic Blueberry Muffins",
        episode_id=episode_id or f"seed-{SLUG}",
        current_hero_url=OLD,
        comments="Use a real deep muffin pan.",
        requested_by="erik@example.com",
    )
    image_revision.claim_generation(
        store, SLUG, worker_id="saga-mini", expected_job_id=view.request["job_id"],
    )
    image_revision.record_candidates(
        store, SLUG, [candidate()], expected_job_id=view.request["job_id"],
    )
    return image_revision.decide(
        store, SLUG, action="select", candidate_id="one", actor="erik@example.com",
    )


def current_row(store: PublicationStore) -> dict:
    return json.loads(store.pages["pages/recipes.json"])["recipes"][0]


def test_seed_publication_and_rollback_update_every_public_surface():
    store = PublicationStore()
    approved = approve(store)

    published = publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert published.state == image_revision.PUBLISHED
    assert current_row(store)["image"].endswith("/one.png")
    assert "images/one.png" in store.pages[f"pages/recipes/{SLUG}/index.html"]
    assert "pages/index.html" in store.pages
    assert "pages/recipes/index.html" in store.pages
    assert published.publication["job_id"] == approved.request["job_id"]

    rolled_back = publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    assert rolled_back.state == image_revision.ROLLED_BACK
    assert current_row(store)["image"] == OLD
    assert OLD in store.pages[f"pages/recipes/{SLUG}/index.html"]


def test_published_rollback_must_be_restored_or_explicitly_finalized_before_reshoot():
    store = PublicationStore()
    approve(store)
    published = publish_image_revision.publish(SLUG, actor="saga-mini", store=store)

    with pytest.raises(image_revision.ImageRevisionError, match="explicitly keep"):
        image_revision.request_revision(
            store,
            recipe_slug=SLUG,
            recipe_title="Classic Blueberry Muffins",
            episode_id="second-shoot",
            current_hero_url=current_row(store)["image"],
            comments="Try a second composition.",
            requested_by="erik@example.com",
        )
    assert image_revision.read_view(store, SLUG).publication == published.publication

    finalized = image_revision.finalize_publication(
        store,
        SLUG,
        actor="erik@example.com",
        current_hero_url=current_row(store)["image"],
    )
    assert finalized.state == image_revision.FINALIZED
    replacement = image_revision.request_revision(
        store,
        recipe_slug=SLUG,
        recipe_title="Classic Blueberry Muffins",
        episode_id="second-shoot",
        current_hero_url=current_row(store)["image"],
        comments="Try a second composition.",
        requested_by="erik@example.com",
    )
    assert replacement.state == image_revision.REQUESTED


def test_finalization_refuses_to_retire_rollback_after_live_hero_drift():
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)

    with pytest.raises(image_revision.ImageRevisionConflict, match="live hero changed"):
        image_revision.finalize_publication(
            store,
            SLUG,
            actor="erik@example.com",
            current_hero_url="/blob-images/someone-else/hero.webp",
        )
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHED


def test_episode_publication_pins_candidate_and_rollback_restores_old_pin():
    episode_id = "2026-W31"
    store = PublicationStore(episode_id=episode_id)
    approve(store, episode_id=episode_id)

    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert store.episodes[episode_id]["hero_image_url"].endswith("/one.png")

    publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    assert store.episodes[episode_id]["hero_image_url"] == "https://blob.example/images/old.png"


def test_interrupted_publication_is_checkpointed_and_resumable():
    store = FailOnceStore()
    approve(store)
    with pytest.raises(OSError, match="simulated"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHING
    assert current_row(store)["image"] == OLD

    completed = publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert completed.state == image_revision.PUBLISHED


def test_operator_can_release_an_abandoned_historical_prewrite_claim():
    store = FailOnceStore()
    approved = approve(store)
    with pytest.raises(OSError, match="simulated"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    control = store.catalog_versions[max(store.catalog_versions)]
    claimed_at = datetime.fromisoformat(control["claimed_at"])
    operation_id = f"historical:{approved.request['job_id']}:publish"

    catalog_publication.release_stale(
        store,
        operation_id,
        actor="saga-mini",
        now=claimed_at + catalog_publication.STALE_CLAIM_AGE,
    )
    sunday = catalog_publication.claim(store, "sunday:after-abandoned-historical")
    catalog_publication.complete(store, sunday)


def test_publication_resume_preserves_unrelated_catalog_edits():
    store = FailOnceStore()
    approve(store)
    with pytest.raises(OSError, match="simulated"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)

    catalog = json.loads(store.pages["pages/recipes.json"])
    catalog["recipes"][0]["description"] = "An editor improved this after the checkpoint."
    store.pages["pages/recipes.json"] = json.dumps(catalog)

    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert current_row(store)["description"] == "An editor improved this after the checkpoint."
    assert current_row(store)["image"].endswith("/one.png")


def test_rollback_changes_only_image_fields_and_preserves_later_edits():
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)

    catalog = json.loads(store.pages["pages/recipes.json"])
    catalog["recipes"][0]["title"] = "A Better Blueberry Muffin Title"
    store.pages["pages/recipes.json"] = json.dumps(catalog)

    publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    restored = current_row(store)
    assert restored["title"] == "A Better Blueberry Muffin Title"
    assert restored["image"] == OLD
    assert restored["image_width"] == 1200
    assert restored["image_height"] == 675


def test_publication_refuses_catalog_drift_after_approval():
    store = PublicationStore()
    approve(store)
    drifted = catalog_row()
    drifted["image"] = "/blob-images/someone-else/hero.webp"
    store.pages["pages/recipes.json"] = json.dumps({"recipes": [drifted]})

    with pytest.raises(image_revision.ImageRevisionConflict, match="changed"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)


def test_publication_refuses_when_approved_png_is_missing():
    store = PublicationStore()
    approve(store)
    store.available_images.clear()

    with pytest.raises(RuntimeError, match="no longer available"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.APPROVED
    assert current_row(store)["image"] == OLD

    replacement = image_revision.request_revision(
        store,
        recipe_slug=SLUG,
        recipe_title="Classic Blueberry Muffins",
        episode_id="replacement-after-publish-precheck",
        current_hero_url=OLD,
        comments="Replace the missing candidate.",
        requested_by="erik@example.com",
    )
    assert replacement.request["job_id"] != ""
    sunday_claim = catalog_publication.claim(store, "sunday:after-publish-precheck")
    catalog_publication.complete(store, sunday_claim)


def test_resumed_publication_rechecks_that_approved_png_still_exists():
    store = FailOnceStore()
    approve(store)
    with pytest.raises(OSError, match="simulated"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    store.available_images.clear()

    with pytest.raises(RuntimeError, match="no longer available"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHING


def test_rollback_precheck_failure_releases_claim_for_replacement_and_sunday(monkeypatch):
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    original_loader = store.load_page_verified

    def fail_catalog_read(path):
        if path == "pages/recipes.json":
            raise OSError("rollback precheck failed")
        return original_loader(path)

    monkeypatch.setattr(store, "load_page_verified", fail_catalog_read)
    with pytest.raises(OSError, match="rollback precheck failed"):
        publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHED

    monkeypatch.setattr(store, "load_page_verified", original_loader)
    sunday_claim = catalog_publication.claim(store, "sunday:after-rollback-precheck")
    catalog_publication.complete(store, sunday_claim)
    image_revision.finalize_publication(
        store,
        SLUG,
        actor="erik@example.com",
        current_hero_url=current_row(store)["image"],
    )
    replacement = image_revision.request_revision(
        store,
        recipe_slug=SLUG,
        recipe_title="Classic Blueberry Muffins",
        episode_id="replacement-after-rollback-precheck",
        current_hero_url=current_row(store)["image"],
        comments="Try a new replacement after rollback precheck failure.",
        requested_by="erik@example.com",
    )
    assert replacement.state == image_revision.REQUESTED


def test_historical_and_sunday_publishers_share_one_cross_runtime_claim(monkeypatch):
    store = PublicationStore()
    approved = approve(store)
    selected = image_revision.selected_candidate(approved)
    image_revision.begin_publication(
        store,
        SLUG,
        actor="saga-mini",
        current_hero_url=OLD,
        target_catalog_url=selected["url"],
        previous_episode_hero_url=None,
        previous_catalog_entry=current_row(store),
    )
    operation_id = f"historical:{approved.request['job_id']}:publish"
    held = catalog_publication.claim(store, operation_id)
    monkeypatch.setattr(episode_renderer, "storage", store)
    sunday = {
        "episode_id": "2026-W99",
        "recipe_id": "new-week",
        "image_urls": ["https://blob.example/images/new-week.png"],
        "stages": {"monday": {"recipe_data": {
            "title": "Sunday Test Cups",
            "category": "savory",
            "description": "A distinct Sunday recipe.",
            "prep_time": 10,
            "cook_time": 20,
            "servings": 12,
            "ingredients": [{"amount": "6", "item": "eggs"}],
            "instructions": ["Bake the cups."],
        }}},
    }

    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="in progress"):
        episode_renderer.publish_recipe_to_catalog(sunday)

    publish_image_revision._publish_locked(
        SLUG, actor="saga-mini", publication_claim=held, store=store,
        fetch=publish_image_revision._fetch_reader,
    )
    episode_renderer.publish_recipe_to_catalog(sunday)
    rows = json.loads(store.pages["pages/recipes.json"])["recipes"]
    assert [row["slug"] for row in rows] == ["sunday-test-cups", SLUG]
    assert rows[1]["image"].endswith("/one.png")


def test_sunday_bypasses_a_warm_stale_catalog_cache_after_historical_publish(monkeypatch):
    store = PublicationStore()
    stale_catalog = store.pages["pages/recipes.json"]
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    # Model a warm Sunday runtime that retained the body from before the
    # historical writer completed. load_page_verified must ignore this cache.
    store.load_page = lambda path: stale_catalog if path == "pages/recipes.json" else store.pages.get(path)
    monkeypatch.setattr(episode_renderer, "storage", store)
    sunday = {
        "episode_id": "2026-W99",
        "recipe_id": "new-week",
        "image_urls": ["https://blob.example/images/new-week.png"],
        "stages": {"monday": {"recipe_data": {
            "title": "Sunday Test Cups",
            "category": "savory",
            "description": "A distinct Sunday recipe.",
            "prep_time": 10,
            "cook_time": 20,
            "servings": 12,
            "ingredients": [{"amount": "6", "item": "eggs"}],
            "instructions": ["Bake the cups."],
        }}},
    }

    episode_renderer.publish_recipe_to_catalog(sunday)
    rows = json.loads(store.pages["pages/recipes.json"])["recipes"]
    assert [row["slug"] for row in rows] == ["sunday-test-cups", SLUG]
    assert rows[1]["image"].endswith("/one.png")


def test_wrong_state_publish_does_not_create_a_claim_and_rollback_still_succeeds():
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    versions_before = len(store.catalog_versions)

    with pytest.raises(RuntimeError, match="not approved"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)

    assert len(store.catalog_versions) == versions_before
    assert publish_image_revision.rollback(SLUG, actor="saga-mini", store=store).state == (
        image_revision.ROLLED_BACK
    )


def test_wrong_state_rollback_does_not_create_a_claim_and_publish_still_succeeds():
    store = PublicationStore()
    approve(store)
    versions_before = len(store.catalog_versions)

    with pytest.raises(RuntimeError, match="not published"):
        publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)

    assert len(store.catalog_versions) == versions_before
    assert publish_image_revision.publish(SLUG, actor="saga-mini", store=store).state == (
        image_revision.PUBLISHED
    )


def test_hard_crash_after_publish_claim_keeps_checkpoint_resumable(monkeypatch):
    store = PublicationStore()
    approve(store)
    original_claim = catalog_publication.claim

    def claim_then_crash(target, operation_id, **kwargs):
        original_claim(target, operation_id, **kwargs)
        raise SystemExit("simulated hard crash after claim")

    monkeypatch.setattr(catalog_publication, "claim", claim_then_crash)
    with pytest.raises(SystemExit, match="hard crash"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHING
    with pytest.raises(image_revision.ImageRevisionError, match="currently publishing"):
        image_revision.request_revision(
            store,
            recipe_slug=SLUG,
            recipe_title="Classic Blueberry Muffins",
            episode_id="replacement-after-crash",
            current_hero_url=OLD,
            comments="Do not replace the resumable operation.",
            requested_by="erik@example.com",
        )

    monkeypatch.setattr(catalog_publication, "claim", original_claim)
    assert publish_image_revision.publish(SLUG, actor="saga-mini", store=store).state == (
        image_revision.PUBLISHED
    )
    sunday_claim = catalog_publication.claim(store, "sunday:after-resumed-publish")
    catalog_publication.complete(store, sunday_claim)


def test_hard_crash_after_rollback_claim_keeps_checkpoint_resumable(monkeypatch):
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    original_claim = catalog_publication.claim

    def claim_then_crash(target, operation_id, **kwargs):
        original_claim(target, operation_id, **kwargs)
        raise SystemExit("simulated hard crash after rollback claim")

    monkeypatch.setattr(catalog_publication, "claim", claim_then_crash)
    with pytest.raises(SystemExit, match="hard crash"):
        publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    assert image_revision.read_view(store, SLUG).state == image_revision.ROLLING_BACK
    with pytest.raises(image_revision.ImageRevisionError, match="currently rolling_back"):
        image_revision.request_revision(
            store,
            recipe_slug=SLUG,
            recipe_title="Classic Blueberry Muffins",
            episode_id="replacement-after-rollback-crash",
            current_hero_url=current_row(store)["image"],
            comments="Do not replace the resumable rollback.",
            requested_by="erik@example.com",
        )

    monkeypatch.setattr(catalog_publication, "claim", original_claim)
    assert publish_image_revision.rollback(SLUG, actor="saga-mini", store=store).state == (
        image_revision.ROLLED_BACK
    )
    sunday_claim = catalog_publication.claim(store, "sunday:after-resumed-rollback")
    catalog_publication.complete(store, sunday_claim)


def test_global_publication_lock_rejects_a_second_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("MUFFIN_IMAGE_PUBLICATION_LOCK", str(tmp_path / "publish.lock"))
    with publish_image_revision._publication_lock():
        with pytest.raises(RuntimeError, match="another historical image publication"):
            with publish_image_revision._publication_lock():
                pass


def test_next_action_only_returns_human_approved_or_resumable_work():
    store = PublicationStore()
    assert publish_image_revision.next_action(store) is None
    approve(store)
    assert publish_image_revision.next_action(store) == {
        "action": "publish", "recipe_slug": SLUG,
    }
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert publish_image_revision.next_action(store) is None


def _stale_reader(store, *, stale: str):
    """A deployment still serving the prior hero on one reader surface."""
    live = publish_image_revision._fetch_reader
    old_row = catalog_row()

    def fetch(url: str) -> str:
        path = url.removeprefix(SITE_BASE).split("?", 1)[0]
        if stale == "home" and path == "/":
            return render_home([old_row])
        if stale == "page" and path == f"/recipes/{SLUG}":
            return publish_image_revision._render_recipe(old_row, [old_row], None)
        return live(url)

    return fetch


@pytest.mark.parametrize("stale", ["home", "page"])
def test_publication_stays_resumable_while_a_reader_surface_shows_the_old_hero(stale):
    store = PublicationStore()
    approve(store)

    with pytest.raises(RuntimeError, match="does not show the intended hero"):
        publish_image_revision.publish(
            SLUG, actor="saga-mini", store=store, fetch=_stale_reader(store, stale=stale),
        )
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHING

    completed = publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    assert completed.state == image_revision.PUBLISHED


@pytest.mark.parametrize("stale", ["home", "page"])
def test_rollback_stays_resumable_while_a_reader_surface_shows_the_published_hero(stale):
    store = PublicationStore()
    approve(store)
    publish_image_revision.publish(SLUG, actor="saga-mini", store=store)
    published = json.loads(store.pages["pages/recipes.json"])["recipes"][0]

    def stale_fetch(url: str) -> str:
        path = url.removeprefix(SITE_BASE).split("?", 1)[0]
        if stale == "home" and path == "/":
            return render_home([published])
        if stale == "page" and path == f"/recipes/{SLUG}":
            return publish_image_revision._render_recipe(published, [published], None)
        return publish_image_revision._fetch_reader(url)

    with pytest.raises(RuntimeError, match="does not show the intended hero"):
        publish_image_revision.rollback(SLUG, actor="saga-mini", store=store, fetch=stale_fetch)
    assert image_revision.read_view(store, SLUG).state == image_revision.ROLLING_BACK

    rolled_back = publish_image_revision.rollback(SLUG, actor="saga-mini", store=store)
    assert rolled_back.state == image_revision.ROLLED_BACK


def test_unreachable_reader_route_leaves_publication_resumable():
    store = PublicationStore()
    approve(store)

    def down(url: str) -> str:
        raise RuntimeError(f"reader route {url} could not be fetched: timed out")

    with pytest.raises(RuntimeError, match="could not be fetched"):
        publish_image_revision.publish(SLUG, actor="saga-mini", store=store, fetch=down)
    assert image_revision.read_view(store, SLUG).state == image_revision.PUBLISHING


def test_request_time_homepage_makes_no_image_variant_probes(monkeypatch):
    def probe(*_args, **_kwargs):
        raise AssertionError("request-time homepage probed storage for image variants")

    monkeypatch.setattr(episode_renderer, "_variants_available", probe)
    monkeypatch.setattr(episode_routes, "_load_catalog_recipes", lambda verified: [catalog_row(), catalog_row()])

    response = asyncio.run(episode_routes.home_page())

    assert response.status_code == 200
