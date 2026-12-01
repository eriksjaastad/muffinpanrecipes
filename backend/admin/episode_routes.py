"""Public routes for serving episode pages, recipe pages, and teaser data.

These endpoints serve content from Vercel Blob to the public site.
No authentication required — the content is public.

Routes:
  /this-week           — Serves the current episode page HTML (progressive)
  /api/episodes/teaser — Returns teaser JSON for the main page
  /                    — Homepage rendered live from the Blob catalog (committed fallback)
  /recipes.json        — Dynamic recipe catalog (blob-first, static fallback)
  /recipes/{slug}      — Individual recipe pages (blob-first, committed fallback)
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import APIRouter, Response
from fastapi.responses import HTMLResponse, JSONResponse

from backend.publishing.analytics import CLARITY_TAG, GA4_TAG, ensure_clarity_tag, ensure_ga4_tag
from backend.publishing.episode_renderer import ensure_intrinsic_image_dimensions
from backend.publishing.static_renderer import render_home, render_recipes_index, render_sitemap
from backend.storage import PageReadError, storage
from backend.utils.episode_integrity import current_episode_id, episode_page_is_due
from backend.utils.logging import get_logger

logger = get_logger(__name__)


def _load_page_for_reader(pathname: str, route: str, *, verified: bool = False) -> str | None:
    """Reader-route read contract (#7833): degrade, loudly.

    ``verified`` reads the current Blob body (metadata ETag checked, process
    cache bypassed) instead of ``load_page``'s cached copy. Only the routes
    that must reflect another runtime's image publish ask for it.

    A failed Blob read (PageReadError) is logged at ERROR with the key and
    cause and then treated exactly like an absent page, so the route serves
    the same fallback it served before load_page learned to raise. Readers
    get last-known-good or placeholder content through a Blob blip instead
    of a 500. Only for public read routes: the catalog WRITE path
    (publish_recipe_to_catalog) and /sitemap.xml stay fail-closed.
    """
    try:
        return storage.load_page_verified(pathname) if verified else storage.load_page(pathname)
    # governance: allow-silent SF002: reader-route degradation contract above; logged at ERROR, and None selects the route's pre-#7833 fallback response
    except PageReadError as exc:
        logger.error(
            "%s: Blob read of %s failed, serving the fallback response: %s",
            route,
            pathname,
            exc,
        )
        return None


_COMMITTED_SRC = Path(__file__).resolve().parents[2] / "src"
_RECIPE_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")


def _committed_page(*parts: str) -> str | None:
    """Read a page committed under src/, the last-known-good reader fallback."""
    path = _COMMITTED_SRC.joinpath(*parts)
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _ensure_privacy_footer(page_html: str) -> str:
    """Add the required Privacy link to stored pages built before card 8907."""
    if not page_html:
        return page_html
    footer_at = page_html.find("<footer")
    if footer_at < 0:
        return page_html
    marker = '<a href="/about">About</a>'
    before_footer, footer = page_html[:footer_at], page_html[footer_at:]
    if 'href="/privacy"' in footer:
        return page_html
    return before_footer + footer.replace(
        marker,
        marker + ' &middot; <a href="/privacy">Privacy</a>',
        1,
    )


# Two routers: one for the public page, one for the API
router = APIRouter(tags=["episodes"])


@router.get("/this-week")
async def this_week_page():
    """Serve the current week's episode page HTML.

    The page is pre-rendered by each cron stage and stored in blob at
    pages/{episode_id}/index.html. Progressively grows through the week.
    """
    episode_id = current_episode_id()
    # Reader contract (#7833): a failed Blob read is logged at ERROR and
    # handled like a missing page (placeholder / 503 logic below).
    page_html = _load_page_for_reader(f"pages/{episode_id}/index.html", "/this-week")
    if page_html:
        # Stored pages survive deploys in Blob. Add the required footer link at
        # read time so the current week is covered before its next cron render.
        return HTMLResponse(content=_ensure_privacy_footer(ensure_clarity_tag(page_html)))

    # No stored page. There are THREE reasons for that, not two, and only one
    # of them is a failure — see episode_page_is_due() for the full rule.
    #
    #   1. No episode record yet (before Monday's cron). Healthy placeholder.
    #   2. A stage COMPLETED but the page is missing. A publish wrote episode
    #      JSON and then failed to write the page. Returning a cheerful 200
    #      there is what let a broken publish look healthy to every downstream
    #      check, since status alone never revealed it (23b1b3d).
    #   3. An episode exists but no stage ever completed — the week is paused
    #      on a failed stage. No page was ever due. This used to take the 503
    #      branch with case 2, which put a 5xx on a sitemap URL for as long as
    #      a week stayed stalled, and short-circuited health_check's own
    #      thin-page suppression before it could run (#7152).
    #
    # Only case 2 is a server-side failure, and it must still say so.
    episode = storage.load_episode(episode_id)
    if episode_page_is_due(episode):
        logger.error(
            "Episode %s has a completed stage but pages/%s/index.html is "
            "missing; serving 503 rather than a healthy-looking placeholder",
            episode_id,
            episode_id,
        )
        return HTMLResponse(
            content=_placeholder_page(episode_id, in_progress=True),
            status_code=503,
            headers={"Retry-After": "300"},
        )

    if episode is not None:
        # Case 3. Worth a log line — the week IS stalled and somebody should
        # know — but the pipeline alerts own that signal, not the reader.
        logger.warning(
            "Episode %s exists with no completed stage; serving the "
            "in-progress placeholder. The week is paused, not broken.",
            episode_id,
        )

    return HTMLResponse(
        content=_placeholder_page(episode_id, in_progress=episode is not None),
        status_code=200,
    )


@router.get("/api/episodes/teaser")
async def get_episode_teaser():
    """Return the latest episode teaser JSON for the main page.

    Once the Sunday stage completes, the recipe becomes the homepage
    Featured hero (top of recipes.json), so the teaser is suppressed
    here at read time. This is the authoritative check — keeping it
    on the read side means a code deploy is enough to fix prod even
    if a stale `pages/latest.json` blob still says `stage: sunday`.

    "Kitchen took the week off" note (#7630): decided at CRON time, not
    here. cron_routes._apply_week_off_note (Monday) and cron_sunday's own
    refuse-to-publish path stamp a `week_off_note` field into whatever they
    write to `pages/latest.json` when the previous week never published; a
    successful Sunday publish's bare `{"status": "published"}` write never
    carries it, which is what clears the note. This endpoint does zero
    extra work and zero extra Blob reads to decide the note — an earlier
    version tried to compute it here per request and needed a second Blob
    read to do it correctly, which is both the wrong cost trade-off (a read
    on every homepage view) and the wrong place to decide it (the read
    path can't know things the cron already knows for free). It just
    passes `week_off_note` through unchanged, exactly like every other
    field in this blob, and `episode_id` stays whatever the current
    episode's own teaser already carries — unchanged in every state, so
    health_check's teaser check needs no special-casing for this feature.
    """
    # Reader contract (#7833): a failed Blob read is logged at ERROR and
    # answered like no teaser ({"status": "no_episode"}).
    teaser_json = _load_page_for_reader("pages/latest.json", "/api/episodes/teaser")
    if teaser_json:
        try:
            data = json.loads(teaser_json)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and data.get("stage") == "sunday":
            return JSONResponse(content={"status": "published"}, status_code=200)
        return Response(content=teaser_json, media_type="application/json")

    return JSONResponse(content={"status": "no_episode"}, status_code=200)


@router.get("/recipes.json")
async def recipes_json():
    """Serve the recipe catalog JSON.

    Tries blob first (dynamically updated by Sunday cron),
    falls back to the static src/recipes.json for pre-cron compatibility.
    """
    # Reader contract (#7833): a failed Blob read is logged at ERROR and
    # served the static fallback below, as an absent catalog is.
    content = _load_page_for_reader("pages/recipes.json", "/recipes.json", verified=True)
    if content:
        return Response(content=content, media_type="application/json")

    # Fallback: static seed file
    static = Path(__file__).resolve().parents[2] / "src" / "recipes.json"
    if static.exists():
        return Response(content=static.read_text(), media_type="application/json")

    return JSONResponse(content={"recipes": []}, status_code=200)


_SITE_BASE = "https://muffinpanrecipes.com"


@router.get("/sitemap.xml")
async def sitemap_xml():
    """Serve a sitemap generated from the live recipe catalog.

    The old static src/sitemap.xml froze at the 10 seed recipes — every
    cron-published recipe since W10 was invisible to crawlers (and one
    listed URL didn't exist at all). Building from the catalog keeps the
    sitemap in lockstep with what Sunday actually publishes.

    Rendering itself lives in static_renderer.render_sitemap — the same
    function the build-time site_builder uses — so there is one sitemap
    algorithm instead of two independently-drifting XML builders.
    """
    catalog_raw = storage.load_page_verified("pages/recipes.json")
    if not catalog_raw:
        static = Path(__file__).resolve().parents[2] / "src" / "recipes.json"
        catalog_raw = static.read_text() if static.exists() else '{"recipes": []}'

    try:
        data = json.loads(catalog_raw)
        recipes = data if isinstance(data, list) else data.get("recipes")
        if not isinstance(recipes, list):
            raise ValueError("catalog has no 'recipes' list")
    except (ValueError, AttributeError):
        # Raise (500) rather than serve a 200 roots-only sitemap: crawlers
        # read that as every recipe URL withdrawn (#7833), the same reason
        # _load_catalog_recipes raises for the /recipes hub.
        logger.error("sitemap: catalog JSON unparseable or malformed")
        raise

    return Response(content=render_sitemap(recipes), media_type="application/xml")


def _load_catalog_recipes(*, verified: bool = False) -> list:
    """Recipe catalog, blob-first with the static seed file as fallback.

    Reader contract (#7833): a failed Blob read is logged at ERROR and
    served the static fallback, as an absent catalog is. Corrupt JSON still
    raises (500).
    """
    raw = _load_page_for_reader("pages/recipes.json", "/recipes", verified=verified)
    if not raw:
        static = Path(__file__).resolve().parents[2] / "src" / "recipes.json"
        raw = static.read_text() if static.exists() else '{"recipes": []}'
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Raise (500) rather than render a 200 hub listing zero recipes,
        # which crawlers and readers would take as a real, empty catalog.
        logger.error("recipes index: catalog JSON unparseable")
        raise
    return data if isinstance(data, list) else data.get("recipes", [])


@router.get("/", include_in_schema=False)
async def home_page():
    """Serve the homepage, rendered from the live Blob catalog.

    Blob is authoritative: a reshoot or weekly publish updates the catalog,
    and this route reflects it without a source commit. The committed
    src/index.html is only the fallback for a catalog with no usable rows.
    Same catalog contract as /recipes: a failed Blob read degrades to the
    committed catalog, unparseable JSON raises. The catalog is read verified
    (not from the process page cache) so a warm Lambda never serves a hero
    that another runtime's image publish has already replaced.
    """
    recipes = _load_catalog_recipes(verified=True)
    if any(isinstance(r, dict) and r.get("slug") and r.get("title") for r in recipes):
        return HTMLResponse(content=render_home(recipes, probe_variants=False))
    committed = _committed_page("index.html")
    if committed is None:
        raise RuntimeError("homepage has no usable catalog and no committed fallback")
    logger.error("homepage: catalog has no usable recipes, serving committed src/index.html")
    return HTMLResponse(content=committed)


@router.get("/recipes")
async def recipes_index():
    """Server-rendered, crawlable hub linking to every recipe (internal-linking
    pass 2). Built live from the catalog so it's always current with zero
    weekly maintenance. Replaces the old bare-/recipes = JS homepage duplicate."""
    return HTMLResponse(content=render_recipes_index(_load_catalog_recipes(verified=True)))


_SEED_RECIPES_CACHE: dict | None = None


def _load_seed_recipes() -> dict:
    """Load the original 10 recipes' data (src/seed_recipes.json), cached.

    These replace the hand-coded static HTML pages — they're rendered
    through the same renderer as cron recipes so there is one source of
    truth for recipe-page structure and SEO.
    """
    global _SEED_RECIPES_CACHE
    cached = _SEED_RECIPES_CACHE
    if cached is not None:
        return cached
    path = Path(__file__).resolve().parents[2] / "src" / "seed_recipes.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        # Do NOT cache the failure — a missing/corrupt file is a deploy bug
        # that should retry (and keep logging loudly) on the next request.
        # Raise (500) rather than return {}: an empty map made every seed
        # recipe answer 404 "Recipe not found", which reads as a real
        # removal to crawlers instead of a server fault.
        logger.error(f"seed recipes load failed (will retry next request): {exc}")
        raise
    _SEED_RECIPES_CACHE = data
    return data


@router.get("/recipes/{slug}")
async def recipe_page(slug: str):
    """Serve an individual recipe page.

    Blob first (cron-generated and reshot recipes), then the page committed
    under src/recipes/, then the seed recipes rendered from data through the
    shared renderer.

    Reader contract (#7833): a failed Blob read is logged at ERROR and a
    seed recipe is still served from data, as before. A non-seed slug then
    raises (500) instead of the "Recipe not found" 404 it used to get: a 404
    for a live recipe during a Blob blip reads to crawlers as a removal.

    The Blob page is read verified (not from the process page cache) so a
    warm Lambda never serves a hero another runtime has already replaced.
    """
    # Validate before any storage or filesystem lookup: the slug becomes a key.
    if not _RECIPE_SLUG.fullmatch(slug):
        return _recipe_not_found()

    # Try blob (cron-generated recipe pages)
    read_error: PageReadError | None = None
    try:
        page = storage.load_page_verified(f"pages/recipes/{slug}/index.html")
    except PageReadError as exc:
        logger.error(
            "/recipes/%s: Blob read of pages/recipes/%s/index.html failed: %s",
            slug,
            slug,
            exc,
        )
        page, read_error = None, exc
    if page:
        page = ensure_intrinsic_image_dimensions(page)
        page = ensure_ga4_tag(ensure_clarity_tag(page))
        return HTMLResponse(content=_ensure_privacy_footer(page))

    # Committed page: the safe fallback for a recipe Blob has not published.
    committed = _committed_page("recipes", slug, "index.html")
    if committed is not None:
        return HTMLResponse(content=committed)

    # Seed recipes — rendered from src/seed_recipes.json (single renderer).
    seed = _load_seed_recipes().get(slug)
    if seed:
        from backend.publishing.episode_renderer import render_seed_recipe_page
        html = render_seed_recipe_page(seed["recipe_data"], seed.get("image", ""), slug)
        return HTMLResponse(content=html)

    if read_error is not None:
        raise read_error

    return _recipe_not_found()


def _recipe_not_found() -> HTMLResponse:
    return HTMLResponse(
        content=f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    {GA4_TAG}
    {CLARITY_TAG}
    <title>Recipe not found | Muffin Pan Recipes</title>
    <meta name="robots" content="noindex">
    <link rel="stylesheet" href="/assets/site.css">
</head>
<body>
    <nav class="site-nav"><a href="/recipes" class="site-nav__back">&larr; Recipes</a></nav>
    <main class="site-main placeholder">
        <p class="placeholder__eyebrow">404</p>
        <h1 class="placeholder__title">Recipe not found</h1>
        <p class="placeholder__body">That recipe is not in the pan. Browse the full recipe library instead.</p>
        <a href="/recipes" class="btn-outline">Browse recipes</a>
    </main>
</body>
</html>""",
        status_code=404,
    )


def _placeholder_page(episode_id: str, in_progress: bool = False) -> str:
    """Simple placeholder for a week with no stored page yet.

    `in_progress` distinguishes the two reader-facing situations. Before
    Monday's cron there is genuinely nothing started. Once an episode record
    exists the team HAS started — telling a reader on Monday evening to "check
    back Monday morning" is just wrong, and that copy was written when the
    only way to reach this page was case 1 (#7152).
    """
    body_copy = (
        "The team is working on this week's recipe right now. "
        "Check back shortly."
        if in_progress
        else "The team hasn't started this week's recipe yet. "
        "Check back Monday morning when the brainstorm begins."
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    {GA4_TAG}
    {CLARITY_TAG}
    <title>This Week's Recipe | Muffin Pan Recipes</title>
    <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>&#x1f9c1;</text></svg>">
    <link rel="stylesheet" href="/assets/site.css">
</head>
<body>
    <nav class="site-nav">
        <a href="/" class="site-nav__back site-nav__back--muted">
            &larr; Return to Library
        </a>
    </nav>
    <main class="site-main placeholder">
        <p class="placeholder__eyebrow">{episode_id}</p>
        <h1 class="placeholder__title">Something's Baking...</h1>
        <p class="placeholder__body">{body_copy}</p>
        <a href="/" class="btn-outline">
            Browse Recipes
        </a>
    </main>
    <footer class="site-footer">
        <p class="site-footer__motto">The struggle is the story.</p>
        <p class="site-footer__copy"><a href="/about">About</a> &middot; <a href="/privacy">Privacy</a> &middot; &copy; 2026 Muffin Pan Recipes</p>
    </footer>
</body>
</html>"""
