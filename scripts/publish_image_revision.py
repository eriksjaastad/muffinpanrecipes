"""Publish or roll back one approved historical recipe-image revision.

The append-only image control is checkpointed before the first mutable write.
Every write is deterministic and idempotent, so a PUBLISHING/ROLLING_BACK
record is a resumable operation rather than an ambiguous success. The record
only becomes terminal once the live homepage and recipe route both serve the
intended hero, so a deployment that still serves committed static pages leaves
the operation resumable instead of recording a success readers cannot see.
"""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from backend.publishing.episode_renderer import (
    _catalog_image_key,
    _hero_image_url,
    _to_local_image_url,
    render_episode_page,
    render_seed_recipe_page,
)
from backend.publishing.static_renderer import SITE_BASE, render_home, render_recipes_index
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


_READER_TIMEOUT_SECONDS = 20
_RECIPE_HERO_BLOCK = re.compile(r'class="recipe-hero__image">(.*?)</div>', re.DOTALL)
_IMAGE_ATTRIBUTE = re.compile(r'\b(?:src|srcset)="([^"]*)"')
_WIDTH_VARIANT = re.compile(r"-\d+w$")


def _fetch_reader(url: str) -> str:
    """GET one public reader URL; any HTTP or network failure raises."""
    request = urllib.request.Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=_READER_TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8")
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError(f"reader route {url} could not be fetched: {exc}") from exc


def _prove_reader_surfaces(
    slug: str,
    *,
    job_id: str,
    home_image: str,
    page_hero: str,
    superseded_image: str,
    fetch: Callable[[str], str],
) -> None:
    """Require the live homepage and recipe route to show the intended hero.

    The Blob writes are not the reader-facing result: a deployment that still
    serves committed static pages would show the prior hero while Blob holds
    the new one. Fetch what readers get and compare the images the markup
    actually serves (src/srcset), not words in the page text.
    """
    proof = urllib.parse.quote(job_id, safe="")
    old = _catalog_image_key(superseded_image)

    def shows_only(markup: str, intended: str) -> bool:
        wanted = _catalog_image_key(intended)
        served = _served_image_keys(markup)
        return wanted in served and (old == wanted or old not in served)

    home = fetch(f"{SITE_BASE}/?image-proof={proof}")
    if not shows_only(home, home_image):
        raise RuntimeError("live homepage does not show the intended hero yet")

    page = fetch(f"{SITE_BASE}/recipes/{slug}?image-proof={proof}")
    block = _RECIPE_HERO_BLOCK.search(page)
    # Only the hero block: the episode gallery may legitimately show other shots,
    # including the superseded hero.
    if block is None or not shows_only(block.group(1), page_hero):
        raise RuntimeError(f"live recipe page {slug!r} does not show the intended hero yet")


def _served_image_keys(markup: str) -> set[str]:
    """Image identities (variant-stable) referenced by src/srcset attributes."""
    keys: set[str] = set()
    for value in _IMAGE_ATTRIBUTE.findall(markup):
        for entry in html.unescape(value).split(","):
            url = entry.split()[0] if entry.split() else ""
            keys.add(_WIDTH_VARIANT.sub("", _catalog_image_key(url)))
    return keys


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
    job_id: str,
    superseded_image: str,
    fetch: Callable[[str], str],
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
    _prove_reader_surfaces(
        str(replacement_row["slug"]),
        job_id=job_id,
        home_image=str(replacement_row.get("image") or ""),
        page_hero=(
            _hero_image_url(episode) if episode is not None else str(replacement_row.get("image") or "")
        ),
        superseded_image=superseded_image,
        fetch=fetch,
    )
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
    fetch: Callable[[str], str],
    store=storage,
) -> image_revision.RevisionView:
    catalog, _ = _catalog(store)
    row_index, current_row = _row(catalog, recipe_slug)
    view = image_revision.read_view(store, recipe_slug)
    if view.state != image_revision.PUBLISHING:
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
        job_id=view.request["job_id"],
        superseded_image=publication["previous_hero_url"],
        fetch=fetch,
    )
    catalog_publication.complete(store, publication_claim)
    return image_revision.mark_published(
        store, recipe_slug, expected_job_id=view.request["job_id"], proof=proof,
    )


def publish(
    recipe_slug: str,
    *,
    actor: str,
    store=storage,
    fetch: Callable[[str], str] | None = None,
) -> image_revision.RevisionView:
    with _publication_lock():
        view = image_revision.read_view(store, recipe_slug)
        if view.state not in {image_revision.APPROVED, image_revision.PUBLISHING}:
            raise RuntimeError("image revision is not approved or resumably publishing")
        if view.state == image_revision.APPROVED:
            catalog, _ = _catalog(store)
            _, current_row = _row(catalog, recipe_slug)
            selected = image_revision.selected_candidate(view)
            if not store.image_exists(selected["path"]):
                raise RuntimeError("approved candidate PNG is no longer available")
            episode = _load_episode(store, view.request["episode_id"])
            previous_episode_hero = (
                str(episode.get("hero_image_url") or "") if episode is not None else None
            )
            view = image_revision.begin_publication(
                store,
                recipe_slug,
                actor=actor,
                current_hero_url=str(current_row.get("image") or ""),
                target_catalog_url=_to_local_image_url(selected["url"]),
                previous_episode_hero_url=previous_episode_hero,
                previous_catalog_entry=current_row,
            )
        job_id = view.request["job_id"]
        operation = catalog_publication.claim(
            store, f"historical:{job_id}:publish", resume_serialized=True,
        )
        return _publish_locked(
            recipe_slug, actor=actor, publication_claim=operation, store=store, fetch=fetch or _fetch_reader,
        )


def _rollback_locked(
    recipe_slug: str,
    *,
    actor: str,
    publication_claim: catalog_publication.Claim,
    fetch: Callable[[str], str],
    store=storage,
) -> image_revision.RevisionView:
    catalog, _ = _catalog(store)
    row_index, current_row = _row(catalog, recipe_slug)
    view = image_revision.read_view(store, recipe_slug)
    if view.state != image_revision.ROLLING_BACK:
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
        job_id=view.request["job_id"],
        superseded_image=publication["target_catalog_url"],
        fetch=fetch,
    )
    catalog_publication.complete(store, publication_claim)
    return image_revision.mark_rolled_back(
        store, recipe_slug, expected_job_id=view.request["job_id"], proof=proof,
    )


def rollback(
    recipe_slug: str,
    *,
    actor: str,
    store=storage,
    fetch: Callable[[str], str] | None = None,
) -> image_revision.RevisionView:
    with _publication_lock():
        view = image_revision.read_view(store, recipe_slug)
        if view.state not in {image_revision.PUBLISHED, image_revision.ROLLING_BACK}:
            raise RuntimeError("image revision is not published or resumably rolling back")
        if view.state == image_revision.PUBLISHED:
            catalog, _ = _catalog(store)
            _, current_row = _row(catalog, recipe_slug)
            view = image_revision.begin_rollback(
                store,
                recipe_slug,
                actor=actor,
                current_hero_url=str(current_row.get("image") or ""),
            )
        job_id = view.request["job_id"]
        operation = catalog_publication.claim(
            store, f"historical:{job_id}:rollback", resume_serialized=True,
        )
        return _rollback_locked(
            recipe_slug, actor=actor, publication_claim=operation, store=store, fetch=fetch or _fetch_reader,
        )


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
    parser.add_argument(
        "action", choices=("next", "run-next", "publish", "rollback", "release-stale-claim")
    )
    parser.add_argument("--slug")
    parser.add_argument("--actor", default="saga-mini")
    parser.add_argument("--operation-id")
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
    if args.action == "release-stale-claim":
        if not args.operation_id:
            parser.error("--operation-id is required for release-stale-claim")
        catalog_publication.release_stale(storage, args.operation_id, actor=args.actor)
        print(json.dumps({"released": args.operation_id}))
        return 0
    if not args.slug:
        parser.error("--slug is required for publish and rollback")
    view = publish(args.slug, actor=args.actor) if args.action == "publish" else rollback(
        args.slug, actor=args.actor,
    )
    print(json.dumps({"recipe_slug": view.recipe_slug, "state": view.state, "version": view.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
