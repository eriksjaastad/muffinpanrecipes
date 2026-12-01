"""Test-only ASGI app backed by the isolated browser-fixture directory."""

from __future__ import annotations

import os
from pathlib import Path

import backend.storage as storage_module

project_root = Path(os.environ["MUFFIN_E2E_PROJECT_ROOT"]).resolve()
storage_module.ROOT = project_root
storage_module.EPISODES_DIR = project_root / "data" / "episodes"
storage_module.SIMULATIONS_DIR = project_root / "data" / "simulations"
storage_module.IMAGES_DIR = project_root / "src" / "assets" / "images"
storage_module.CHARACTER_MEMORY_DIR = project_root / "data" / "character_memory"
storage_module.PHOTO_CONTROL_DIR = project_root / "data" / "photo_control"

from backend.admin.app import create_admin_app  # noqa: E402
from backend.storage import storage  # noqa: E402
from backend.utils import image_revision  # noqa: E402


def _seed_revision(slug: str, *, published: bool = False) -> None:
    requested = image_revision.request_revision(
        storage,
        recipe_slug=slug,
        recipe_title=slug.replace("-", " ").title(),
        episode_id="2026-W01",
        current_hero_url="/assets/images/e2e-browser-fixture.svg",
        comments="Browser interaction fixture.",
        requested_by="e2e@localhost",
    )
    image_revision.claim_generation(
        storage, slug, worker_id="e2e-worker", expected_job_id=requested.request["job_id"],
    )
    image_revision.record_candidates(
        storage,
        slug,
        [{
            "candidate_id": "candidate-one",
            "url": "/assets/images/e2e-browser-fixture.svg",
            "path": "src/assets/images/e2e-browser-fixture.svg",
            "sha256": "a" * 64,
            "width": 1536,
            "height": 1024,
            "blockers": [],
        }],
        expected_job_id=requested.request["job_id"],
    )
    if not published:
        return
    image_revision.decide(
        storage,
        slug,
        action="select",
        candidate_id="candidate-one",
        actor="e2e@localhost",
    )
    view = image_revision.begin_publication(
        storage,
        slug,
        actor="e2e-worker",
        current_hero_url="/assets/images/e2e-browser-fixture.svg",
        target_catalog_url="/assets/images/e2e-published-fixture.svg",
        previous_episode_hero_url="/assets/images/e2e-browser-fixture.svg",
        previous_catalog_entry={
            "slug": slug,
            "title": slug.replace("-", " ").title(),
            "image": "/assets/images/e2e-browser-fixture.svg",
        },
    )
    image_revision.mark_published(
        storage,
        slug,
        expected_job_id=view.request["job_id"],
        proof={"catalog_sha256": "a" * 64, "recipe_page_sha256": "b" * 64},
    )


_seed_revision("e2e-approve-cups")
_seed_revision("e2e-reject-cups")
_seed_revision("e2e-rollback-cups", published=True)
_seed_revision("e2e-finalize-cups", published=True)

app = create_admin_app(project_root=project_root)
