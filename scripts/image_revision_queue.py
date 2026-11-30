"""Mini-side operator for historical recipe-image revision jobs.

This script owns durable queue state and candidate ingestion. It deliberately
does not call an image provider: an OpenClaw automation claims a job, uses its
configured OAuth image tool, inspects the outputs, then passes a bounded
manifest back here. Approval and publication remain separate operations.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from PIL import Image

from backend.storage import storage
from backend.utils import image_revision


def load_catalog(store=storage) -> list[dict[str, Any]]:
    raw = store.load_page("pages/recipes.json")
    if raw is None:
        raise RuntimeError("published catalog is absent")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("published catalog is not valid JSON") from exc
    recipes = payload.get("recipes") if isinstance(payload, dict) else None
    if not isinstance(recipes, list):
        raise RuntimeError("published catalog has no recipes list")
    return [item for item in recipes if isinstance(item, dict)]


def next_job(catalog: list[dict[str, Any]], store=storage) -> dict[str, Any] | None:
    for recipe in catalog:
        slug = recipe.get("slug")
        if not isinstance(slug, str):
            continue
        view = image_revision.read_view(store, slug)
        if view.state != image_revision.REQUESTED:
            continue
        return {
            "recipe_slug": slug,
            "recipe_title": recipe.get("title", ""),
            "episode_id": recipe.get("episode_id", ""),
            "job_id": view.request["job_id"],
            "comments": image_revision.open_private_text(view.request["comments"]),
            "current_hero_url": view.request["current_hero_url"],
            "description": recipe.get("description", ""),
            "ingredients": recipe.get("ingredients", []),
            "instructions": recipe.get("instructions", []),
            "yield": recipe.get("yield", ""),
        }
    return None


def generation_prompt(job: dict[str, Any]) -> str:
    ingredients = json.dumps(job.get("ingredients") or [], ensure_ascii=False)
    instructions = json.dumps(job.get("instructions") or [], ensure_ascii=False)
    comments = str(job.get("comments") or "").strip() or "No additional editor direction."
    return (
        "Use case: photorealistic-natural\n"
        "Asset type: Muffin Pan Recipes historical recipe hero candidate\n"
        f"Recipe: {job['recipe_title']}\n"
        f"Description: {job.get('description', '')}\n"
        f"Yield: {job.get('yield', '')}\n"
        f"Ingredients (authoritative): {ingredients}\n"
        f"Instructions (authoritative): {instructions}\n"
        f"Editor direction: {comments}\n"
        "Create an ordinary, believable, unretouched home-kitchen food photograph. "
        "Show only ingredients and structures supported by the recipe. If a muffin pan is visible, "
        "use conventional deep wells and seat every portion inside its own well: the rim must visibly "
        "overlap the lower food body and only the plausible baked top may rise above it. No floating "
        "food, shallow fake wells, fused geometry, cloned portions, invented garnish, giant hollow "
        "interiors, text, watermark, hands, or people. Use neutral indirect daylight and natural variation."
    )


def _manifest(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("candidate manifest is unreadable") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("candidates"), list):
        raise RuntimeError("candidate manifest has no candidates list")
    return payload


def ingest_candidates(
    recipe_slug: str,
    job_id: str,
    manifest_path: Path,
    store=storage,
    notifier=None,
) -> image_revision.RevisionView:
    payload = _manifest(manifest_path)
    if payload.get("recipe_slug") != recipe_slug or payload.get("job_id") != job_id:
        raise RuntimeError("candidate manifest does not match the claimed job")
    view = image_revision.read_view(store, recipe_slug)
    if view.state != image_revision.GENERATING or view.request["job_id"] != job_id:
        raise RuntimeError("candidate manifest does not belong to the current generating job")
    items = payload["candidates"]
    if not 1 <= len(items) <= image_revision.MAX_CANDIDATES:
        raise RuntimeError(
            f"candidate manifest must contain 1-{image_revision.MAX_CANDIDATES} candidates"
        )

    # Validate the complete bounded manifest before the first external write.
    # A malformed later entry or stale retry must leave no orphan Blob objects.
    prepared = []
    seen_hashes: set[str] = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise RuntimeError("candidate manifest entry is not an object")
        blockers = item.get("blockers")
        if (
            not isinstance(blockers, list)
            or len(blockers) > image_revision.MAX_BLOCKERS
            or not all(
                isinstance(value, str)
                and 0 < len(value.strip()) <= 120
                and "\x00" not in value
                for value in blockers
            )
        ):
            raise RuntimeError(f"candidate {index} blockers must be a bounded string list")
        source = Path(str(item.get("file") or "")).expanduser().resolve()
        try:
            raw = source.read_bytes()
            with Image.open(source) as image:
                image.verify()
            with Image.open(source) as image:
                width, height = image.size
                image_format = image.format
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"candidate {index} is not a readable image") from exc
        if image_format != "PNG" or width < 512 or height < 512:
            raise RuntimeError(f"candidate {index} must be a PNG at least 512px on each edge")
        digest = image_revision.candidate_sha256(raw)
        if digest in seen_hashes:
            raise RuntimeError("candidate manifest contains duplicate image content")
        seen_hashes.add(digest)
        candidate_id = f"{index:02d}-{digest[:12]}"
        path = f"src/assets/images/revisions/{recipe_slug}/{job_id}/{candidate_id}.png"
        prepared.append((candidate_id, path, raw, digest, width, height, blockers))

    records = []
    for candidate_id, path, raw, digest, width, height, blockers in prepared:
        url = store.save_image(path, raw)
        records.append({
            "candidate_id": candidate_id,
            "url": url,
            "path": path,
            "sha256": digest,
            "width": width,
            "height": height,
            "blockers": blockers,
        })
    view = image_revision.record_candidates(
        store, recipe_slug, records, expected_job_id=job_id,
    )
    if notifier is None and store is storage:
        from backend.utils.discord import notify_image_revision_ready

        notifier = notify_image_revision_ready
    if notifier is not None:
        delivered = bool(notifier(recipe_slug, view.request["recipe_title"], len(records)))
        view = image_revision.record_notification(
            store, recipe_slug, delivered=delivered, expected_job_id=job_id,
        )
        if not delivered:
            raise RuntimeError(
                "candidates are ready but the review notification failed; run notify to retry"
            )
    return view


def retry_notification(recipe_slug: str, job_id: str, store=storage, notifier=None):
    view = image_revision.read_view(store, recipe_slug)
    if view.state != image_revision.READY or view.request["job_id"] != job_id:
        raise RuntimeError("notification does not belong to the current ready job")
    if notifier is None:
        from backend.utils.discord import notify_image_revision_ready

        notifier = notify_image_revision_ready
    delivered = bool(notifier(recipe_slug, view.request["recipe_title"], len(view.candidates)))
    view = image_revision.record_notification(
        store, recipe_slug, delivered=delivered, expected_job_id=job_id,
    )
    if not delivered:
        raise RuntimeError("review notification failed and remains owed")
    return view


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("next")
    claim = sub.add_parser("claim")
    claim.add_argument("--slug", required=True)
    claim.add_argument("--job-id", required=True)
    claim.add_argument("--worker-id", default="saga-mini")
    prompt = sub.add_parser("prompt")
    prompt.add_argument("--slug", required=True)
    prompt.add_argument("--job-id", required=True)
    ingest = sub.add_parser("ingest")
    ingest.add_argument("--slug", required=True)
    ingest.add_argument("--job-id", required=True)
    ingest.add_argument("--manifest", type=Path, required=True)
    notify = sub.add_parser("notify")
    notify.add_argument("--slug", required=True)
    notify.add_argument("--job-id", required=True)
    fail = sub.add_parser("fail")
    fail.add_argument("--slug", required=True)
    fail.add_argument("--job-id", required=True)
    fail.add_argument("--error-code", required=True)
    args = parser.parse_args()

    if args.command == "next":
        print(json.dumps(next_job(load_catalog()), ensure_ascii=False))
        return 0
    job = next_job(load_catalog())
    if args.command == "prompt":
        if job is None or job["recipe_slug"] != args.slug or job["job_id"] != args.job_id:
            raise RuntimeError("requested job is not the next current job")
        print(generation_prompt(job))
        return 0
    if args.command == "claim":
        view = image_revision.claim_generation(
            storage, args.slug, worker_id=args.worker_id, expected_job_id=args.job_id,
        )
    elif args.command == "ingest":
        view = ingest_candidates(args.slug, args.job_id, args.manifest)
    elif args.command == "notify":
        view = retry_notification(args.slug, args.job_id)
    else:
        view = image_revision.record_failure(
            storage, args.slug, expected_job_id=args.job_id, error_code=args.error_code,
        )
    print(json.dumps({"recipe_slug": view.recipe_slug, "state": view.state, "version": view.version}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
