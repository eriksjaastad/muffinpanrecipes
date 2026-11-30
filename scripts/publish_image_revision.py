"""Publish or roll back one approved historical recipe-image revision.

The append-only image control is checkpointed before the first mutable write.
Every write is deterministic and idempotent, so a PUBLISHING/ROLLING_BACK
record is a resumable operation rather than an ambiguous success.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from backend.publishing.episode_renderer import (
    _catalog_image_key,
    _to_local_image_url,
    render_episode_page,
    render_seed_recipe_page,
)
from backend.publishing.static_renderer import render_home, render_recipes_index
from backend.storage import storage
from backend.utils import catalog_publication, image_revision


@contextmanager
def _publication_lock():
    """Enforce the documented one-recipe-at-a-time Mini publication limit."""
    path = Path(
        os.environ.get(
            "MUFFIN_IMAGE_PUBLICATION_LOCK",
            "~/.local/state/muffinpanrecipes/image-revision-publication.lock",
        )
    ).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another historical image publication is active") from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _catalog(store) -> tuple[dict[str, Any], str]:
    loader = getattr(store, "load_page_verified", store.load_page)
    raw = loader("pages/recipes.json")
    if raw is None:
        raise RuntimeError("published catalog is absent")
    try:
        catalog = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("published catalog is not valid JSON") from exc
    if not isinstance(catalog, dict) or not isinstance(catalog.get("recipes"), list):
        raise RuntimeError("published catalog is malformed")
    return catalog, raw


def _row(catalog: dict[str, Any], slug: str) -> tuple[int, dict[str, Any]]:
    found = [
        (index, value)
        for index, value in enumerate(catalog["recipes"])
        if isinstance(value, dict) and value.get("slug") == slug
    ]
    if len(found) != 1:
        raise RuntimeError(f"catalog must contain exactly one row for {slug!r}")
    return found[0]


def _minutes(value: object, fallback: int) -> int:
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else fallback


def _servings(value: object, fallback: int = 12) -> int:
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else fallback


def _seed_recipe_data(row: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct the shared renderer input from the durable catalog row."""
    return {
        "title": row.get("title", "Muffin Pan Recipe"),
        "description": row.get("description", ""),
        "category": row.get("category", "Savory"),
        "cuisine": row.get("cuisine", ""),
        "prep_time": _minutes(row.get("prep"), 15),
        "cook_time": _minutes(row.get("cook"), 20),
        "servings": _servings(row.get("yield")),
        "ingredients": copy.deepcopy(row.get("ingredients") or []),
        "instructions": copy.deepcopy(row.get("instructions") or []),
    }


def _load_episode(store, episode_id: str) -> dict[str, Any] | None:
    if not episode_id or episode_id.startswith("seed-"):
        return None
    loader = getattr(store, "load_episode_verified", store.load_episode_strict)
    episode = loader(episode_id)
    if not isinstance(episode, dict):
        raise RuntimeError(f"published episode {episode_id!r} is missing")
    return copy.deepcopy(episode)


def _render_recipe(row: dict[str, Any], catalog_rows: list[dict], episode: dict | None) -> str:
    slug = str(row["slug"])
    if episode is None:
        return render_seed_recipe_page(
            _seed_recipe_data(row), str(row.get("image") or ""), slug, catalog=catalog_rows,
        )
    return render_episode_page(
        episode,
        image_url=_to_local_image_url(str(episode.get("hero_image_url") or "")) or None,
        canonical_slug=slug,
        catalog=catalog_rows,
    )


def _write_bundle(
    store,
    *,
    catalog: dict[str, Any],
    row_index: int,
    replacement_row: dict[str, Any],
    episode_id: str,
    episode: dict[str, Any] | None,
) -> dict[str, str]:
    updated = copy.deepcopy(catalog)
    updated["recipes"][row_index] = copy.deepcopy(replacement_row)
    rows = updated["recipes"]
    recipe_html = _render_recipe(replacement_row, rows, episode)
    catalog_text = json.dumps(updated, indent=2) + "\n"
    home_html = render_home(rows)
    library_html = render_recipes_index(rows)

    if episode is not None:
        store.save_episode(episode_id, episode)
    # Write leaf/public presentation documents before the live catalog. The
    # catalog is the discovery pointer used by the homepage client; making it
    # last avoids advertising a new hero while its recipe page is still old.
    store.save_page(f"pages/recipes/{replacement_row['slug']}/index.html", recipe_html)
    store.save_page("pages/index.html", home_html)
    store.save_page("pages/recipes/index.html", library_html)
    store.save_page("pages/recipes.json", catalog_text)

    # Read back through the storage abstraction. Same-request caches are the
    # authoritative just-written bodies while the public CDN propagates.
    written_catalog = store.load_page("pages/recipes.json")
    written_page = store.load_page(f"pages/recipes/{replacement_row['slug']}/index.html")
    written_home = store.load_page("pages/index.html")
    written_library = store.load_page("pages/recipes/index.html")
    if (
        written_catalog != catalog_text
        or written_page != recipe_html
        or written_home != home_html
        or written_library != library_html
    ):
        raise RuntimeError("image publication read-back did not match the intended write")
    proof = {
        "catalog_sha256": _sha(written_catalog),
        "recipe_page_sha256": _sha(written_page),
        "home_sha256": _sha(written_home),
        "library_sha256": _sha(written_library),
    }
    if episode is not None:
        proof["episode_sha256"] = _sha(json.dumps(episode, sort_keys=True))
    return proof


def _publish_locked(
    recipe_slug: str,
    *,
    actor: str,
    publication_claim: catalog_publication.Claim,
    store=storage,
) -> image_revision.RevisionView:
    catalog, _ = _catalog(store)
    row_index, current_row = _row(catalog, recipe_slug)
    view = image_revision.read_view(store, recipe_slug)
    if view.state == image_revision.APPROVED:
        selected = image_revision.selected_candidate(view)
        if not store.image_exists(selected["path"]):
            raise RuntimeError("approved candidate PNG is no longer available")
        # Candidate ingestion guarantees the canonical PNG. WebP siblings are
        # intentionally best-effort, so they must never become the live source
        # of truth unless their existence is separately proven.
        target_catalog_url = _to_local_image_url(selected["url"])
        episode = _load_episode(store, view.request["episode_id"])
        previous_episode_hero = (
            str(episode.get("hero_image_url") or "") if episode is not None else None
        )
        view = image_revision.begin_publication(
            store,
            recipe_slug,
            actor=actor,
            current_hero_url=str(current_row.get("image") or ""),
            target_catalog_url=target_catalog_url,
            previous_episode_hero_url=previous_episode_hero,
            previous_catalog_entry=current_row,
        )
    elif view.state != image_revision.PUBLISHING:
        raise RuntimeError("image revision is not approved or resumably publishing")

    publication = view.publication or {}
    selected = image_revision.selected_candidate(view)
    if not store.image_exists(selected["path"]):
        raise RuntimeError("approved candidate PNG is no longer available")
    expected_images = {publication["previous_hero_url"], publication["target_catalog_url"]}
    if current_row.get("image") not in expected_images:
        raise RuntimeError("catalog hero changed outside this checkpointed publication")
    # Preserve unrelated catalog edits made after the image checkpoint. Only
    # the versioned hero fields belong to this operation.
    replacement = copy.deepcopy(current_row)
    replacement.update({
        "image": publication["target_catalog_url"],
        "image_width": selected["width"],
        "image_height": selected["height"],
    })
    episode = _load_episode(store, view.request["episode_id"])
    if episode is not None:
        current_episode_hero = str(episode.get("hero_image_url") or "")
        allowed = {
            str(publication.get("previous_episode_hero_url") or ""),
            publication["target_hero_url"],
        }
        if current_episode_hero not in allowed and _catalog_image_key(current_episode_hero) not in {
            _catalog_image_key(value) for value in allowed
        }:
            raise RuntimeError("episode hero changed outside this checkpointed publication")
        episode["hero_image_url"] = publication["target_hero_url"]
    proof = _write_bundle(
        store,
        catalog=catalog,
        row_index=row_index,
        replacement_row=replacement,
        episode_id=view.request["episode_id"],
        episode=episode,
    )
    catalog_publication.complete(store, publication_claim)
    return image_revision.mark_published(
        store, recipe_slug, expected_job_id=view.request["job_id"], proof=proof,
    )


def publish(recipe_slug: str, *, actor: str, store=storage) -> image_revision.RevisionView:
    with _publication_lock():
        view = image_revision.read_view(store, recipe_slug)
        if view.state not in {image_revision.APPROVED, image_revision.PUBLISHING}:
            raise RuntimeError("image revision is not approved or resumably publishing")
        job_id = view.request["job_id"]
        operation = catalog_publication.claim(
            store, f"historical:{job_id}:publish",
        )
        try:
            return _publish_locked(
                recipe_slug, actor=actor, publication_claim=operation, store=store,
            )
        except Exception:
            # APPROVED proves begin_publication never checkpointed, so no
            # public write can have started. A replacement request proves the
            # old operation is no longer addressable. In either case the
            # shared catalog claim must not outlive this failed attempt.
            latest = image_revision.read_view(store, recipe_slug)
            if latest.request and (
                latest.request["job_id"] != job_id
                or latest.state == image_revision.APPROVED
            ):
                catalog_publication.complete(store, operation)
            raise


def _rollback_locked(
    recipe_slug: str,
    *,
    actor: str,
    publication_claim: catalog_publication.Claim,
    store=storage,
) -> image_revision.RevisionView:
    catalog, _ = _catalog(store)
    row_index, current_row = _row(catalog, recipe_slug)
    view = image_revision.read_view(store, recipe_slug)
    if view.state == image_revision.PUBLISHED:
        view = image_revision.begin_rollback(
            store, recipe_slug, actor=actor, current_hero_url=str(current_row.get("image") or ""),
        )
    elif view.state != image_revision.ROLLING_BACK:
        raise RuntimeError("image revision is not published or resumably rolling back")
    publication = view.publication or {}
    if current_row.get("image") not in {
        publication["target_catalog_url"], publication["previous_hero_url"],
    }:
        raise RuntimeError("catalog hero changed outside this checkpointed rollback")
    # Roll back only the image fields. Later editorial changes to title,
    # description, ingredients, or other metadata must survive.
    replacement = copy.deepcopy(current_row)
    previous = publication["previous_catalog_entry"]
    replacement["image"] = publication["previous_hero_url"]
    for field in ("image_width", "image_height"):
        if field in previous:
            replacement[field] = previous[field]
        else:
            replacement.pop(field, None)
    episode = _load_episode(store, view.request["episode_id"])
    if episode is not None:
        current_episode_hero = str(episode.get("hero_image_url") or "")
        allowed = {
            publication["target_hero_url"],
            str(publication.get("previous_episode_hero_url") or ""),
        }
        if current_episode_hero not in allowed and _catalog_image_key(current_episode_hero) not in {
            _catalog_image_key(value) for value in allowed
        }:
            raise RuntimeError("episode hero changed outside this checkpointed rollback")
        previous_episode_hero = publication.get("previous_episode_hero_url")
        if previous_episode_hero:
            episode["hero_image_url"] = previous_episode_hero
        else:
            episode.pop("hero_image_url", None)
    proof = _write_bundle(
        store,
        catalog=catalog,
        row_index=row_index,
        replacement_row=replacement,
        episode_id=view.request["episode_id"],
        episode=episode,
    )
    catalog_publication.complete(store, publication_claim)
    return image_revision.mark_rolled_back(
        store, recipe_slug, expected_job_id=view.request["job_id"], proof=proof,
    )


def rollback(recipe_slug: str, *, actor: str, store=storage) -> image_revision.RevisionView:
    with _publication_lock():
        view = image_revision.read_view(store, recipe_slug)
        if view.state not in {image_revision.PUBLISHED, image_revision.ROLLING_BACK}:
            raise RuntimeError("image revision is not published or resumably rolling back")
        job_id = view.request["job_id"]
        operation = catalog_publication.claim(
            store, f"historical:{job_id}:rollback",
        )
        try:
            return _rollback_locked(
                recipe_slug, actor=actor, publication_claim=operation, store=store,
            )
        except Exception:
            latest = image_revision.read_view(store, recipe_slug)
            # PUBLISHED proves begin_rollback never checkpointed, so no
            # rollback write can have started. Keep the claim only for the
            # resumable ROLLING_BACK state.
            if latest.request and (
                latest.request["job_id"] != job_id
                or latest.state == image_revision.PUBLISHED
            ):
                catalog_publication.complete(store, operation)
            raise


def next_action(store=storage) -> dict[str, str] | None:
    """Return the first deterministic publication action owed by the queue."""
    catalog, _ = _catalog(store)
    for row in catalog["recipes"]:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str):
            continue
        view = image_revision.read_view(store, row["slug"])
        if view.state in {image_revision.APPROVED, image_revision.PUBLISHING}:
            return {"action": "publish", "recipe_slug": row["slug"]}
        if view.state == image_revision.ROLLING_BACK:
            return {"action": "rollback", "recipe_slug": row["slug"]}
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("next", "run-next", "publish", "rollback"))
    parser.add_argument("--slug")
    parser.add_argument("--actor", default="saga-mini")
    args = parser.parse_args()
    if args.action == "next":
        print(json.dumps(next_action()))
        return 0
    if args.action == "run-next":
        owed = next_action()
        if owed is None:
            print("null")
            return 0
        args.slug = owed["recipe_slug"]
        args.action = owed["action"]
    if not args.slug:
        parser.error("--slug is required for publish and rollback")
    view = publish(args.slug, actor=args.actor) if args.action == "publish" else rollback(
        args.slug, actor=args.actor,
    )
    print(json.dumps({"recipe_slug": view.recipe_slug, "state": view.state, "version": view.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
