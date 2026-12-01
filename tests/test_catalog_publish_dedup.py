"""Catalog publish deduplication for Sunday re-fire protection."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from backend.publishing import episode_renderer
from backend.utils import catalog_publication
from tests.test_historical_image_revision import Store


def _episode(
    *,
    title: str = "Herbed Sausage Sunrise Cups",
    episode_id: str = "2026-W20",
    recipe_id: str = "e9f30301",
    image_url: str = "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/e9f30301.png",
) -> dict:
    return {
        "episode_id": episode_id,
        "recipe_id": recipe_id,
        "image_urls": [image_url],
        "stages": {
            "monday": {
                "recipe_data": {
                    "title": title,
                    "category": "breakfast",
                    "description": "Savory breakfast cups with herbs.",
                    "prep_time": 15,
                    "cook_time": 20,
                    "servings": 12,
                    "ingredients": [
                        {"amount": "6", "item": "eggs"},
                        {"amount": "4 oz", "item": "sausage"},
                    ],
                    "instructions": [
                        "Whisk the eggs.",
                        "Fold in sausage and bake.",
                    ],
                }
            }
        },
    }


def test_publish_recipe_to_catalog_skips_existing_slug():
    catalog = {"recipes": [{"slug": "herbed-sausage-sunrise-cups"}]}

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps(catalog)), \
         patch.object(episode_renderer.storage, "save_page") as save_page:
        result = episode_renderer.publish_recipe_to_catalog(_episode())

    assert result is None
    save_page.assert_not_called()


def test_publish_recipe_to_catalog_skips_new_slug_with_existing_image():
    catalog = {
        "recipes": [
            {
                "slug": "herbed-sausage-sunrise-cups",
                "image": "/blob-images/e9f30301.webp",
                "ingredients": ["6 eggs", "4 oz sausage"],
                "instructions": ["Whisk the eggs.", "Fold in sausage and bake."],
            }
        ]
    }

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps(catalog)), \
         patch.object(episode_renderer.storage, "save_page") as save_page:
        result = episode_renderer.publish_recipe_to_catalog(
            _episode(title="Cheddar Turkey Breakfast Rounds")
        )

    assert result is None
    save_page.assert_not_called()


def test_publish_recipe_to_catalog_skips_new_slug_with_existing_body():
    catalog = {
        "recipes": [
            {
                "slug": "different-title",
                "image": "/blob-images/different-image.webp",
                "description": "Savory breakfast cups with herbs.",
                "ingredients": ["6 eggs", "4 oz sausage"],
                "instructions": ["Whisk the eggs.", "Fold in sausage and bake."],
            }
        ]
    }

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps(catalog)), \
         patch.object(episode_renderer.storage, "save_page") as save_page:
        result = episode_renderer.publish_recipe_to_catalog(
            _episode(title="Cheddar Turkey Breakfast Rounds", image_url="/blob-images/other.png")
        )

    assert result is None
    save_page.assert_not_called()


def test_publish_recipe_to_catalog_prepends_distinct_recipe_with_identity_metadata():
    catalog = {"recipes": []}
    saved: dict[str, str] = {}

    def fake_save_page(pathname: str, content: str) -> str:
        saved["pathname"] = pathname
        saved["content"] = content
        return "/pages/recipes.json"

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps(catalog)), \
         patch.object(episode_renderer.storage, "save_page", side_effect=fake_save_page):
        result = episode_renderer.publish_recipe_to_catalog(_episode())

    assert result == "/pages/recipes.json"
    assert saved["pathname"] == "pages/recipes.json"
    recipes = json.loads(saved["content"])["recipes"]
    assert recipes[0]["slug"] == "herbed-sausage-sunrise-cups"
    assert recipes[0]["episode_id"] == "2026-W20"
    assert recipes[0]["recipe_id"] == "e9f30301"


def test_successful_catalog_write_does_not_swallow_claim_completion_failure():
    held = catalog_publication.Claim(version=1, operation_id="sunday:test")
    with patch.object(
        episode_renderer.storage,
        "load_page_verified",
        return_value=json.dumps({"recipes": []}),
    ), patch.object(
        episode_renderer.storage,
        "save_page",
        return_value="/pages/recipes.json",
    ) as save_page, patch.object(
        catalog_publication,
        "claim",
        return_value=held,
    ), patch.object(
        catalog_publication,
        "complete",
        side_effect=catalog_publication.CatalogPublicationConflict("completion failed"),
    ):
        with pytest.raises(catalog_publication.CatalogPublicationConflict, match="completion failed"):
            episode_renderer.publish_recipe_to_catalog(_episode())

    save_page.assert_called_once()



def test_ambiguous_catalog_write_completes_claim_when_verified_body_landed():
    episode = _episode()
    held = catalog_publication.Claim(version=1, operation_id="sunday:test")
    landed = {"recipes": [{
        "slug": "herbed-sausage-sunrise-cups",
        "episode_id": "2026-W20",
    }]}

    with patch.object(
        episode_renderer.storage,
        "load_page_verified",
        side_effect=[json.dumps({"recipes": []}), json.dumps(landed)],
    ), patch.object(
        episode_renderer.storage,
        "save_page",
        side_effect=TimeoutError("response lost after write"),
    ), patch.object(
        catalog_publication,
        "claim",
        return_value=held,
    ), patch.object(catalog_publication, "complete") as complete:
        assert episode_renderer.publish_recipe_to_catalog(episode) is None

    complete.assert_called_once_with(episode_renderer.storage, held)


def test_sunday_rerun_completes_a_claim_when_the_catalog_body_already_landed(monkeypatch):
    """A retry may complete an exact landed write but cannot own another write."""
    store = Store()
    saved = {}

    def save_page(_path, body):
        saved["body"] = body
        return "/pages/recipes.json"

    monkeypatch.setattr(episode_renderer, "storage", store)
    store.load_page_verified = lambda _path: saved.get("body", json.dumps({"recipes": []}))
    store.save_page = save_page
    original_complete = catalog_publication.complete
    calls = 0

    def fail_first_complete(target, held):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise catalog_publication.CatalogPublicationConflict("simulated receipt loss")
        original_complete(target, held)

    monkeypatch.setattr(catalog_publication, "complete", fail_first_complete)
    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="receipt loss"):
        episode_renderer.publish_recipe_to_catalog(_episode())
    assert store.read_catalog_publication_control()["state"] == "claimed"

    assert episode_renderer.publish_recipe_to_catalog(_episode()) is None
    assert store.read_catalog_publication_control()["state"] == "completed"


def test_prewrite_catalog_read_failure_aborts_the_claim_and_retry_succeeds(monkeypatch):
    store = Store()
    monkeypatch.setattr(episode_renderer, "storage", store)
    reads = iter([OSError("transient metadata failure"), json.dumps({"recipes": []})])

    def load_page_verified(_path):
        result = next(reads)
        if isinstance(result, Exception):
            raise result
        return result

    store.load_page_verified = load_page_verified
    store.save_page = lambda _path, _body: "/pages/recipes.json"

    with pytest.raises(OSError, match="transient metadata failure"):
        episode_renderer.publish_recipe_to_catalog(_episode())
    aborted = store.read_catalog_publication_control()
    assert aborted["state"] == "completed"
    assert aborted["resolution"] == "aborted_before_write"

    assert episode_renderer.publish_recipe_to_catalog(_episode()) == "/pages/recipes.json"


def test_same_operation_cannot_refresh_or_steal_an_active_claim():
    store = Store()
    first = catalog_publication.claim(store, "historical:job-1:publish")
    first_at = datetime.fromisoformat(store.catalog_versions[first.version]["claimed_at"])

    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="still in progress"):
        with patch.object(catalog_publication, "datetime") as clock:
            clock.now.return_value = first_at + timedelta(hours=2)
            catalog_publication.claim(store, "historical:job-1:publish")

    assert store.read_catalog_publication_control()["version"] == first.version


def test_complete_if_active_finishes_only_the_named_current_claim():
    store = Store()
    catalog_publication.claim(store, "sunday:2026-W20:cups")

    assert catalog_publication.complete_if_active(store, "sunday:2026-W20:cups") is True
    assert store.read_catalog_publication_control()["state"] == "completed"

    catalog_publication.claim(store, "historical:job-2:publish")
    assert catalog_publication.complete_if_active(store, "sunday:2026-W20:cups") is False
    assert store.read_catalog_publication_control()["operation_id"] == "historical:job-2:publish"
    assert store.read_catalog_publication_control()["state"] == "claimed"


def test_exact_normal_completion_is_idempotent_but_stale_release_is_not():
    store = Store()
    held = catalog_publication.claim(store, "sunday:2026-W20:cups")
    catalog_publication.complete(store, held)
    catalog_publication.complete(store, held)

    abandoned = catalog_publication.claim(store, "sunday:2026-W21:cups")
    claimed_at = datetime.fromisoformat(store.catalog_versions[abandoned.version]["claimed_at"])
    catalog_publication.release_stale(
        store, abandoned.operation_id, actor="saga-mini", now=claimed_at + timedelta(hours=1),
    )
    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="no longer active"):
        catalog_publication.complete(store, abandoned)


def test_completion_race_does_not_accept_a_stale_release(monkeypatch):
    store = Store()
    held = catalog_publication.claim(store, "sunday:2026-W20:cups")
    original_create = store.create_catalog_publication_control_version

    def stale_release_wins(version, body):
        if body.get("resolution") is None:
            original_create(version, {
                "control_id": "catalog",
                "version": version,
                "state": "completed",
                "operation_id": held.operation_id,
                "resolution": "released_stale",
                "write_id": "operator-release",
            })
            raise catalog_publication.PhotoControlConflict("release won the CAS")
        original_create(version, body)

    monkeypatch.setattr(store, "create_catalog_publication_control_version", stale_release_wins)
    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="lost its claim"):
        catalog_publication.complete(store, held)
    assert store.read_catalog_publication_control()["resolution"] == "released_stale"


def test_stale_claim_release_is_exact_and_age_gated():
    store = Store()
    catalog_publication.claim(store, "historical:job-1:publish")
    claimed_at = datetime.fromisoformat(store.catalog_versions[1]["claimed_at"])

    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="not stale enough"):
        catalog_publication.release_stale(
            store, "historical:job-1:publish", actor="saga-mini",
            now=claimed_at + timedelta(minutes=59),
        )
    with pytest.raises(catalog_publication.CatalogPublicationConflict, match="changed before release"):
        catalog_publication.release_stale(
            store, "historical:other-job:publish", actor="saga-mini",
            now=claimed_at + timedelta(hours=2),
        )
    assert store.read_catalog_publication_control()["state"] == "claimed"

    catalog_publication.release_stale(
        store, "historical:job-1:publish", actor="saga-mini",
        now=claimed_at + timedelta(hours=1),
    )
    released = store.read_catalog_publication_control()
    assert released["state"] == "completed"
    assert released["resolution"] == "released_stale"
    assert released["released_by"] == "saga-mini"


def _written_row(save_page) -> dict:
    """Return the single catalog row publish_recipe_to_catalog just wrote."""
    payload = json.loads(save_page.call_args.args[1])
    return payload["recipes"][-1]


def test_catalog_row_image_follows_the_pinned_hero() -> None:
    """#6965: the card image is the hero that actually won, not image_urls[0].

    image_urls[0] is always round_1/macro_closeup, so before this every card showed
    the macro shot even for weeks whose winner was overhead_flatlay.
    """
    episode = _episode(title="Pinned Hero Cups")
    episode["image_urls"] = [
        "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/e9f30301/round_1/macro_closeup.png"
    ]
    episode["hero_image_url"] = (
        "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/e9f30301/round_1/overhead_flatlay.png"
    )

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps({"recipes": []})), \
         patch.object(episode_renderer.storage, "save_page") as save_page:
        episode_renderer.publish_recipe_to_catalog(episode)

    assert _written_row(save_page)["image"] == "/blob-images/e9f30301/round_1/overhead_flatlay.webp"


def test_catalog_row_falls_back_to_image_urls_without_a_pinned_hero() -> None:
    """Forward-only: the 25 pre-2026-09-05 rows have no hero_image_url and must not move."""
    episode = _episode(title="Legacy Cups")
    episode["image_urls"] = [
        "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/e9f30301/round_1/macro_closeup.png"
    ]
    assert "hero_image_url" not in episode

    with patch.object(episode_renderer.storage, "load_page_verified", return_value=json.dumps({"recipes": []})), \
         patch.object(episode_renderer.storage, "save_page") as save_page:
        episode_renderer.publish_recipe_to_catalog(episode)

    assert _written_row(save_page)["image"] == "/blob-images/e9f30301/round_1/macro_closeup.webp"
