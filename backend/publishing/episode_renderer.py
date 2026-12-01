"""Render episode JSON into a viewable HTML recipe page.

Called after each cron stage to regenerate the page with the latest content.
The page is uploaded to Vercel Blob and served via a rewrite rule.

Progressive rendering:
  - Monday: Title + brainstorm conversation, "Photo coming Wednesday" placeholder
  - Tuesday: + recipe development conversation
  - Wednesday: + hero image + photography conversation with inline shots
  - Thursday-Saturday: + additional conversations
  - Sunday: Full recipe page with card, ingredients, instructions, all conversations
"""

from __future__ import annotations

import html
import json
import os
import re
from pathlib import Path
from typing import Optional

from backend.publishing.analytics import CLARITY_TAG, GA4_TAG
from backend.recipe_model import catalog_slug, clean_title, ingredient_text, slugify
from backend.storage import (
    JPEG_FALLBACK_HEIGHT,
    JPEG_FALLBACK_WIDTH,
    SOCIAL_IMAGE_SIZE,
    SOCIAL_IMAGE_SUFFIX,
    WEBP_VARIANT_WIDTHS,
    _canonical_png_key,
    _jpeg_fallback_key,
    storage,
)
from backend.utils import catalog_publication, episode_integrity
from backend.utils.pan_library import SIZES, pan_size_of
from backend.utils.recipe_copy import INTRO_PLACEHOLDER
from backend.utils.logging import get_logger
from backend.utils.text_sanitize import sanitize_text

logger = get_logger(__name__)


# Character metadata for chat bubble styling
CHARACTERS = {
    "Margaret Chen": {"slug": "margaret", "initials": "MC", "role": "Head Baker"},
    "Marcus Reid": {"slug": "marcus", "initials": "MR", "role": "Copywriter"},
    "Stephanie 'Steph' Whitmore": {"slug": "steph", "initials": "SW", "role": "Project Manager"},
    "Steph Whitmore": {"slug": "steph", "initials": "SW", "role": "Project Manager"},
    "Julian Torres": {"slug": "julian", "initials": "JT", "role": "Art Director"},
    "Devon Park": {"slug": "devon", "initials": "DP", "role": "Site Architect"},
    "Ria Castillo": {"slug": "ria", "initials": "RC", "role": "Social Media Manager"},
}

STAGE_LABELS = {
    "monday": "Monday &middot; Brainstorm",
    "tuesday": "Tuesday &middot; Recipe Development",
    "wednesday": "Wednesday &middot; Photography",
    "thursday": "Thursday &middot; Copywriting",
    "friday": "Friday &middot; Final Review",
    "saturday": "Saturday &middot; Deployment",
    "sunday": "Sunday &middot; Published",
}

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

BLOB_CDN_PREFIX = "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/"
SEO_DESCRIPTION_MAX_LENGTH = 155
_SOCIAL_IMAGE_SAFE_EXTENSIONS = (".png", ".jpg", ".jpeg")
_GENERATED_IMAGE_DIMENSIONS = (1536, 1536)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_IMG_SRC = re.compile(r"\bsrc\s*=\s*([\"'])(.*?)\1", re.IGNORECASE)
_IMG_DIMENSION = re.compile(
    r"\s+(?:width|height)\s*=\s*(?:[\"][^\"]*[\"]|['][^']*[']|[^\s>]+)",
    re.IGNORECASE,
)


def _image_dimensions(image_url: str) -> tuple[int, int]:
    """Return the intrinsic dimensions for a rendered image.

    Seed images are checked from the repository so the attributes stay true if
    an asset is replaced. Generated photography lives in Blob and is produced
    at 1536x1536 by the Nano Banana path; that measured production dimension is
    the safe fallback when only a public URL is available to the renderer.
    """
    path = image_url.split("?", 1)[0].split("#", 1)[0]
    if path.lower().endswith(SOCIAL_IMAGE_SUFFIX):
        return SOCIAL_IMAGE_SIZE
    if re.search(r"-\d+w\.jpg$", path, re.IGNORECASE):
        return JPEG_FALLBACK_WIDTH, JPEG_FALLBACK_HEIGHT
    webp_variant = re.search(r"-(\d+)w\.webp$", path, re.IGNORECASE)
    if webp_variant:
        width = int(webp_variant.group(1))
        return width, width
    if path.startswith("/assets/"):
        asset_path = Path(__file__).resolve().parents[2] / "src" / path.removeprefix("/")
        if asset_path.is_file():
            try:
                from PIL import Image

                with Image.open(asset_path) as image:
                    return image.size
            except (OSError, ValueError):
                logger.warning("Could not read intrinsic dimensions for %s", asset_path)
        else:
            logger.warning("Local asset for intrinsic dimensions was not found: %s", asset_path)
    return _GENERATED_IMAGE_DIMENSIONS


def _format_dimension_attrs(width: int, height: int) -> str:
    """Format a pixel size as ``width``/``height`` attributes for an ``img``."""
    return f'width="{width}" height="{height}"'


def _intrinsic_image_attributes(image_url: str) -> str:
    """Format true pixel dimensions for an ``img`` element."""
    width, height = _image_dimensions(image_url)
    return _format_dimension_attrs(width, height)


def ensure_intrinsic_image_dimensions(page_html: str) -> str:
    """Add true dimensions to images in trusted legacy rendered pages.

    Blob pages outlive renderer deployments. Pages produced before intrinsic
    dimensions were required still need reserved layout space when served by
    the live recipe route. Current pages are returned byte-for-byte.
    """

    def upgrade(tag: re.Match[str]) -> str:
        value = tag.group(0)
        if re.search(r"\swidth\s*=", value, re.IGNORECASE) and re.search(
            r"\sheight\s*=", value, re.IGNORECASE
        ):
            return value
        source = _IMG_SRC.search(value)
        if source is None:
            return value
        image_url = source.group(2)
        # Width-limited variants preserve their source aspect ratio, which
        # cannot be reconstructed from the URL alone. Never invent a height.
        if re.search(r"-\d+w\.(?:webp|jpg)(?:[?#]|$)", image_url, re.IGNORECASE):
            return value
        # Replace a lone stale dimension too; a width/height pair must describe
        # the same source and is derived by the renderer's existing contract.
        value = _IMG_DIMENSION.sub("", value)
        dimensions = _intrinsic_image_attributes(image_url)
        closing = "/>" if value.endswith("/>") else ">"
        return f"{value[:-len(closing)].rstrip()} {dimensions}{closing}"

    return _IMG_TAG.sub(upgrade, page_html)


# storage._encode_jpeg_fallback center-crops every JPEG <img>-fallback
# sibling to exactly this HERO_ASPECT-shaped (16:9) size (#7185 review round
# 4) — TRUE BY CONSTRUCTION, not measured or guessed, so the renderer can
# always state both width and height without reading the source at all.
# Three earlier attempts got this wrong: round 1 reused the source's own
# (guessed) dimensions unscaled; round 2 tried a real scaled height and
# omitted it when unknowable, which failed scripts/health_check.py's
# requirement that every <img> carry both width and height; round 3 fixed
# THAT with a fixed 1200x1200 SQUARE crop, which was true-by-construction
# but visually wrong — it discards real content before the hero box's own
# `object-fit: cover` crops again, for any source whose aspect ratio isn't
# already square. 1200x675 (HERO_ASPECT's 16:9) matches the hero box exactly
# — see storage._encode_jpeg_fallback's docstring for why that crops nothing
# further, and storage.HERO_ASPECT for the site.css rule it must track.
JPEG_FALLBACK_DIMENSIONS: tuple[int, int] = (JPEG_FALLBACK_WIDTH, JPEG_FALLBACK_HEIGHT)


def _step_name(text: str, index: int) -> str:
    """Concise label for a recipe HowToStep.

    Google's Recipe structured-data guidance flags steps lacking a `name`.
    Derive one from the step text — first sentence, capped at a word
    boundary — falling back to 'Step N' only if the text is empty.
    """
    text = (text or "").strip()
    first = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0].strip().rstrip(".!?").strip()
    if len(first) > 60:
        first = first[:60].rsplit(" ", 1)[0].strip() or first[:60]
    return first or f"Step {index + 1}"


_VERCEL_RANDOM_SUFFIX_RE = re.compile(r"-[A-Za-z0-9]{20,}\.png$", re.IGNORECASE)


def _to_webp_url(image_url: str) -> str:
    """Return the WebP sibling URL for a PNG image URL (#5251).

    storage._upload_webp_sibling uploads `<path>.webp` at a deterministic
    blob key alongside every `<path>.png`, so this rewriter drops the
    Vercel random-suffix (if present) and swaps `.png` → `.webp`.

    Examples:
        images/abc.png                           → images/abc.webp
        images/abc-9VSOT4SGhaUDoAUDM3kZPqxd3.png → images/abc.webp
        images/abc.jpg                           → images/abc.jpg (passthrough)
    """
    if not image_url:
        return image_url
    # Split off any query/fragment so rewrites preserve them.
    path, sep, tail = image_url.partition("?")
    if not sep:
        path, sep, tail = image_url.partition("#")
    if not path.lower().endswith(".png"):
        return image_url
    # storage._canonical_png_key drops Vercel's random-hash suffix if present
    # (historical uploads before the deterministic-pathname fix still have
    # it; deterministic uploads land at the clean base name and this no-ops)
    # — the SAME function storage._webp_variant_key uses, so the full-size
    # sibling and the width-limited variants never disagree about the key.
    stripped = _canonical_png_key(path)
    webp_path = stripped[:-4] + ".webp"
    return webp_path + (sep + tail if sep else "")


def _variant_lookup_key(image_url: str) -> str:
    """Normalize a rendered image URL to the key WebP-variant checks use (#6755).

    Mirrors _catalog_image_key's approach: the cloud backend's blob keys
    strip 'assets/' while the filesystem backend keeps it, but both nest
    photography under an 'images/' directory, so everything after the last
    '/images/' segment (or the '/blob-images/' rewrite) is the same
    identity either way — which is exactly what storage.image_variants_
    available expects.
    """
    path = (image_url or "").split("?", 1)[0].split("#", 1)[0]
    if "/blob-images/" in path:
        return path.split("/blob-images/", 1)[1]
    if "/images/" in path:
        return path.split("/images/", 1)[1]
    return path.lstrip("/")


def _variants_available(png_url: str, variant_cache: dict[str, bool] | None = None) -> bool:
    """Whether width-limited WebP variants exist for png_url's PNG (#6755).

    ORDERING HAZARD: a srcset candidate that 404s breaks that image for
    whichever browser picks it, so a missing variant must fall back to the
    single full-size candidate rather than ever emitting the smaller ones —
    see _to_webp_srcset. ``variant_cache`` scopes the check to once per
    image per render_episode_page call: the same photo can appear in both
    the hero slot and the BTS gallery, and a render should ask storage once
    rather than re-issuing the same existence check per call site.
    """
    lookup_key = _variant_lookup_key(png_url)
    if not lookup_key.lower().endswith(".png"):
        return False
    if variant_cache is not None and lookup_key in variant_cache:
        return variant_cache[lookup_key]
    available = storage.image_variants_available(lookup_key)
    if variant_cache is not None:
        variant_cache[lookup_key] = available
    return available


def _to_jpeg_fallback_url(image_url: str) -> str:
    """Return the sized-JPEG fallback sibling URL for a PNG image URL (#7185).

    Delegates the key computation to storage._jpeg_fallback_key — the SAME
    function the uploader (_upload_jpeg_fallback), the backfill script, and
    the existence probe (_jpeg_fallback_available -> storage.
    jpeg_fallback_available) all call — rather than re-deriving the naming
    convention here. Before this, the probe checked an unstripped (suffixed)
    key while this function stripped the Vercel random-suffix independently;
    a historical PNG could pass the probe and still 404 in the browser
    (review finding on #7185). Routing all four through one function makes
    that impossible by construction. A non-PNG URL (already a WebP/JPEG
    sibling, or a seed asset) passes through unchanged.
    """
    if not image_url:
        return image_url
    path, sep, tail = image_url.partition("?")
    if not sep:
        path, sep, tail = image_url.partition("#")
    if not path.lower().endswith(".png"):
        return image_url
    jpeg_path = _jpeg_fallback_key(path)
    return jpeg_path + (sep + tail if sep else "")


def _jpeg_fallback_available(png_url: str, variant_cache: dict[str, bool] | None = None) -> bool:
    """Whether the sized JPEG <img> fallback exists for png_url's PNG (#7185).

    Shares variant_cache with _variants_available (same lifetime: once per
    image per render_episode_page call) but under a distinct key so the two
    existence checks never collide in the same dict. Unlike the WebP srcset's
    ORDERING HAZARD, a missing JPEG fallback has a safe, cheap answer: keep
    serving the raw PNG src rather than ever pointing <img> at a URL that
    hasn't been backfilled yet (scripts/backfill_image_variants.py).
    """
    lookup_key = _variant_lookup_key(png_url)
    if not lookup_key.lower().endswith(".png"):
        return False
    cache_key = f"jpeg-fallback:{lookup_key}"
    if variant_cache is not None and cache_key in variant_cache:
        return variant_cache[cache_key]
    available = storage.jpeg_fallback_available(lookup_key)
    if variant_cache is not None:
        variant_cache[cache_key] = available
    return available


def _insert_width_descriptor(webp_url: str, width: int) -> str:
    """Return webp_url's '-{width}w' variant sibling, preserving query/fragment."""
    path, sep, tail = webp_url.partition("?")
    if not sep:
        path, sep, tail = webp_url.partition("#")
    if not path.lower().endswith(".webp"):
        return webp_url
    variant_path = path[:-5] + f"-{width}w.webp"
    return variant_path + (sep + tail if sep else "")


def _to_webp_srcset(image_url: str, variant_cache: dict[str, bool] | None = None) -> str:
    """Build a width-described srcset for image_url's WebP sibling (#6755).

    Emits 400w/800w downscaled candidates plus the full-size sibling — so
    the browser can pick something smaller than the 1536px original on a
    narrow viewport — but ONLY when storage confirms the smaller variants
    actually exist. An image uploaded before this feature shipped (until
    scripts/backfill_image_variants.py runs) falls back to the single
    full-size candidate it already had; see _variants_available.
    """
    # Catalog entries store the hero as the .webp sibling; recipe pages pass
    # the .png. Accept both — variants are keyed by the PNG, so derive it.
    png_url = image_url
    if image_url.lower().split("?", 1)[0].endswith(".webp"):
        head, sep, tail = image_url.partition("?")
        png_url = head[:-5] + ".png" + (sep + tail if sep else "")
    webp_url = _to_webp_url(png_url)
    if not webp_url or webp_url == png_url:
        return webp_url
    if not _variants_available(png_url, variant_cache):
        return webp_url

    full_width, _ = _image_dimensions(png_url)
    candidates = [
        f"{_insert_width_descriptor(webp_url, width)} {width}w"
        for width in WEBP_VARIANT_WIDTHS
    ]
    candidates.append(f"{webp_url} {full_width}w")
    return ", ".join(candidates)


def _seo_description(description: str, max_length: int = SEO_DESCRIPTION_MAX_LENGTH) -> str:
    """Bound a description for search/social snippets without changing copy.

    The visible editorial paragraph and Recipe JSON-LD retain the complete
    description. Search and social cards have a finite preview surface, so
    only those metadata values use this word-boundary truncation. A short
    description is returned unchanged; an unusually long unbroken token is
    capped without inventing a partial word boundary.
    """
    text = (description or "").strip()
    if len(text) <= max_length:
        return text
    if max_length <= 1:
        return text[:max_length]

    candidate = text[: max_length - 1].rstrip()
    if " " in candidate:
        candidate = candidate.rsplit(" ", 1)[0].rstrip()
    return f"{candidate}\N{HORIZONTAL ELLIPSIS}"


def _has_safe_social_image_format(image_url: str) -> bool:
    """Return whether a URL names a broadly supported social image format."""
    path = image_url.split("?", 1)[0].split("#", 1)[0].lower()
    return path.endswith(_SOCIAL_IMAGE_SAFE_EXTENSIONS)


def _to_social_image_url(image_url: str) -> str:
    """Return the deterministic social sibling URL for a PNG image."""
    if not image_url:
        return image_url
    path, sep, tail = image_url.partition("?")
    if not sep:
        path, sep, tail = image_url.partition("#")
    if not path.lower().endswith(".png"):
        return image_url
    return path[:-4] + SOCIAL_IMAGE_SUFFIX + (sep + tail if sep else "")


def _select_social_image_url(page_image_url: str, social_image_url: str = "") -> str:
    """Choose a safe image URL for ``og:image`` and ``twitter:image``.

    A publisher may pass an existing purpose-built PNG/JPEG through
    ``social_image_url``. Otherwise a PNG page image maps to the deterministic
    ``.social.jpg`` sibling created by storage (or the historical backfill).
    The renderer does not generate or crop an asset, and it does not replace
    the page's PNG/JPEG fallback with WebP for social crawlers whose format
    support varies. For a WebP-only asset, it keeps the real URL.
    An unsupported explicit format is ignored rather than making social
    previews less compatible.
    """
    candidate = _to_local_image_url(str(social_image_url or "").strip())
    if not candidate:
        candidate = _to_social_image_url(page_image_url)
    if candidate:
        if _has_safe_social_image_format(candidate):
            return candidate
        logger.warning(
            "Ignoring unsupported social image format: %s",
            candidate,
        )
        derived = _to_social_image_url(page_image_url)
        if _has_safe_social_image_format(derived):
            return derived
    return page_image_url


def _to_local_image_url(blob_url: str) -> str:
    """Convert a raw blob CDN URL to a relative /blob-images/ path.

    e.g. https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/a9b98b08/round_1/hero.png
      -> /blob-images/a9b98b08/round_1/hero.png

    Also handles old-format URLs without store ID prefix:
    https://blob.vercel-storage.com/images/... -> /blob-images/...
    """
    if not blob_url:
        return blob_url
    if blob_url.startswith(BLOB_CDN_PREFIX):
        return "/blob-images/" + blob_url[len(BLOB_CDN_PREFIX):]
    # Old-format URLs (W10 era) without store ID
    old_prefix = "https://blob.vercel-storage.com/images/"
    if blob_url.startswith(old_prefix):
        return "/blob-images/" + blob_url[len(old_prefix):]
    return blob_url


def _hero_image_url(episode: dict) -> str:
    """Pick the recipe-page hero image.

    Prefer the art director's confirmed winner (the shot the vision pass and
    hero-variety rotation actually selected). Historically the page hero was
    hardwired to image_urls[0] — always the macro_closeup — so the winner only
    ever reached the OG/social thumbnail, and the page never varied. Falling
    back to image_urls[0] keeps older episodes (no confirmed_winner) unchanged.
    """
    # A published week's hero is PINNED (Erik, 2026-08-22): once Sunday has
    # rendered the page, re-rendering it must never re-pick the picture. The
    # Sunday publish writes hero_image_url; the first live full rebuild
    # (2026-09-05) showed why — the "prefer the confirmed winner" rule below
    # post-dates 20 of the 25 published pages and would have swapped their
    # heroes, several to a top-level copy that was never uploaded.
    pinned = str(episode.get("hero_image_url") or "").strip()
    if pinned:
        return pinned
    winner = episode.get("stages", {}).get("wednesday", {}).get("confirmed_winner")
    if not isinstance(winner, dict):
        winner = {}
    featured = winner.get("featured_image", "")
    if featured:
        url = storage.get_image_url(featured)
        if url:
            return url
    image_urls = episode.get("image_urls", [])
    return image_urls[0] if image_urls else ""


def _char_info(name: str) -> dict:
    """Look up character info, falling back to generic."""
    for key, info in CHARACTERS.items():
        if key.lower() in name.lower() or name.lower() in key.lower():
            return {**info, "name": name}
    slug = name.lower().split()[0] if name else "unknown"
    initials = "".join(w[0].upper() for w in name.split()[:2]) if name else "??"
    return {"slug": slug, "initials": initials, "name": name, "role": "Team Member"}


def _render_chat_message(
    msg: dict,
    image_url_map: dict[str, str] | None = None,
    variant_cache: dict[str, bool] | None = None,
) -> str:
    """Render a single chat message as HTML."""
    char_name = msg.get("character", "Unknown")
    message = html.escape(sanitize_text(msg.get("message", "")))
    info = _char_info(char_name)
    slug = info["slug"]
    attachments = msg.get("attachments", [])

    images_html = ""
    if attachments and image_url_map:
        img_tags = []
        for att in attachments:
            url = image_url_map.get(att, "")
            if url:
                webp_srcset = _to_webp_srcset(url, variant_cache)
                # The canonical PNG remains the fallback.  The plain JPEG
                # sibling was never consumed by a renderer and is no longer
                # uploaded; only the purpose-built social JPEG remains.
                fallback_url = url
                escaped_fallback = html.escape(fallback_url)
                dimensions = _intrinsic_image_attributes(fallback_url)
                image = (
                    f'<img src="{escaped_fallback}" alt="Photography option" '
                    f'{dimensions} loading="lazy" decoding="async">'
                )
                if webp_srcset and webp_srcset != url:
                    # Gallery images render at max-width 24rem / 384px
                    # (.chat-msg__images img, site.css) — sizes matches that.
                    image = (
                        f'<picture>'
                        f'<source srcset="{html.escape(webp_srcset)}" type="image/webp" '
                        f'sizes="(max-width: 400px) 100vw, 384px">'
                        f'{image}'
                        f'</picture>'
                    )
                img_tags.append(image)
        if img_tags:
            images_html = f'<div class="chat-msg__images">{"".join(img_tags)}</div>'

    role = info.get("role", "")
    role_html = f' <span class="chat-role">&middot;</span> <span class="chat-role">{html.escape(role)}</span>' if role else ""

    return f"""
            <div class="chat-msg">
                <div class="avatar avatar-{slug} avatar--msg">{info['initials']}</div>
                <div>
                    <p class="chat-msg__meta">{html.escape(char_name)}{role_html}</p>
                    <div class="chat-bubble chat-{slug}">
                        <p>{message}</p>{images_html}
                    </div>
                </div>
            </div>"""


def _build_image_url_map(episode: dict) -> dict[str, str]:
    """Build mapping from relative image paths to blob CDN URLs."""
    wed = episode.get("stages", {}).get("wednesday", {})
    paths = wed.get("image_paths", []) or episode.get("image_paths", [])
    urls = wed.get("image_urls", []) or episode.get("image_urls", [])

    url_map = {}
    for path, url in zip(paths, urls):
        if path and url:
            url_map[path] = _to_local_image_url(url)
    return url_map


def _render_conversation_section(episode: dict, variant_cache: dict[str, bool] | None = None) -> str:
    """Render the full week's conversation as HTML sections."""
    sections = []
    has_any_dialogue = False
    image_url_map = _build_image_url_map(episode)
    if variant_cache is None:
        # Same image can recur across days' attachments; scope the cache to
        # this section's render even when the caller doesn't share one (#6755).
        variant_cache = {}

    for day in DAYS:
        stage = episode.get("stages", {}).get(day, {})
        dialogue = stage.get("dialogue", [])
        if not dialogue:
            continue

        has_any_dialogue = True
        label = STAGE_LABELS.get(day, day.title())
        messages_html = "\n".join(
            _render_chat_message(m, image_url_map, variant_cache) for m in dialogue
        )

        sections.append(f"""
        <div class="stage-divider">
            <span class="stage-divider__label">{label}</span>
        </div>

        <div class="conversation">
{messages_html}
        </div>""")

    if not has_any_dialogue:
        return """
        <div class="conversation-empty">
            <p class="conversation-empty__lead">The conversation hasn't started yet.</p>
            <p>Check back as the team develops this recipe throughout the week.</p>
        </div>"""

    return "\n".join(sections)


RELATED_RECIPE_COUNT = 4
# Stray taxonomy value -> canonical category. The site uses Breakfast / Savory
# / Sweet / Party; "Dessert" was a one-off mislabel. Kept as a defensive net so
# a future stray value can't silently strand a page in a category of one.
_CATEGORY_ALIASES = {"dessert": "sweet"}


def _canon_category(category: str) -> str:
    c = (category or "").strip().lower()
    return _CATEGORY_ALIASES.get(c, c)


def _load_catalog_safe() -> list:
    """Load the recipe catalog for related-links. Never raises — a missing or
    unreadable catalog just means no related block, never a broken render."""
    try:
        raw = storage.load_page_verified("pages/recipes.json")
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else data.get("recipes", [])
    # governance: allow-silent SF002: related links are optional page decoration; [] omits the related block and the rest of the page renders correctly
    except Exception as exc:
        logger.warning(
            f"Related-recipes catalog unavailable, rendering without related links: "
            f"{type(exc).__name__}: {exc}"
        )
        return []


def build_related_recipes(catalog, current_slug, current_category, n=RELATED_RECIPE_COUNT):
    """Pick contextual, balanced, deterministic related recipes.

    The old implementation selected the first alphabetic recipes for every
    page, which made early titles absorb internal authority. Build the small
    directed graph deterministically, assigning each source its lowest-
    inbound candidates and preferring the same category on ties. This keeps
    the footer contextual while distributing incoming links evenly.

    One recipe yields one set of links, whether or not its slug is already in
    the catalog. Sunday renders the same recipe twice around the catalog
    insert — /this-week before, /recipes/{slug} after — so "slug not in the
    catalog" is half of every publish, not an edge case. A missing current
    slug is synthesized into the item set so the graph has the same shape
    either way.

    Ordering is keyed on slug, never on title: the synthesized entry has no
    title to sort by, and a title-keyed order would move a recipe to a
    different point in the graph walk depending on whether the catalog
    already carried its title.
    """
    if n <= 0:
        return []

    items = [
        {
            "title": r.get("title", ""),
            "slug": r.get("slug", ""),
            "cat": _canon_category(r.get("category", "")),
        }
        for r in (catalog or [])
        if r.get("slug") and r.get("title")
    ]

    current_slug = str(current_slug) if current_slug else ""
    if not any(item["slug"] == current_slug for item in items):
        # Pre-insert render: stand the page in for itself. Its title is never
        # emitted (a page never links to itself), only its slug and category
        # matter, and both are known before the catalog knows them.
        items.append(
            {
                "title": "",
                "slug": current_slug,
                "cat": _canon_category(current_category),
            }
        )

    items.sort(key=lambda x: x["slug"])

    incoming = {item["slug"]: 0 for item in items}
    picks: list[dict] = []
    for source in items:
        candidates = [item for item in items if item["slug"] != source["slug"]]
        candidates.sort(
            key=lambda item: (
                incoming[item["slug"]],
                item["cat"] != source["cat"],
                item["slug"],
            )
        )
        picks_for_source = candidates[:n]
        if source["slug"] == current_slug:
            picks = picks_for_source
        for item in picks_for_source:
            incoming[item["slug"]] += 1

    return [{"title": x["title"], "slug": x["slug"]} for x in picks]


def _related_block_html(related: list) -> str:
    """Footer block of crawlable internal recipe links (real <a href>, no JS).
    Empty string when there is nothing to link."""
    if not related:
        return ""
    links = "\n".join(
        f'            <li><a href="/recipes/{r["slug"]}">'
        f'{html.escape(r["title"])}</a></li>'
        for r in related
    )
    return (
        '\n    <nav class="related" aria-label="More recipes">\n'
        '        <p class="related__title">More Muffin Pan Recipes</p>\n'
        f'        <ul class="related__list">\n{links}\n        </ul>\n'
        '    </nav>\n'
    )


def render_episode_page(
    episode: dict,
    image_url: Optional[str] = None,
    *,
    with_conversation: bool = True,
    canonical_slug: Optional[str] = None,
    catalog: Optional[list] = None,
    social_image_url: Optional[str] = None,
) -> str:
    """Generate the full recipe page HTML from episode data.

    This is the main entry point. Called after each cron stage to
    regenerate the page with whatever content exists so far.

    `with_conversation=False` suppresses the behind-the-scenes dialogue
    section entirely — used for the original seed recipes, which have no
    episode/dialogue behind them (see render_seed_recipe_page).

    `canonical_slug` overrides the slug used in the canonical/og:url when
    the page is served under a slug that differs from slugify(title) — the
    seed recipes' hand-chosen catalog slugs do.

    `social_image_url` is an optional existing PNG/JPEG for social cards. When
    omitted, PNG page images use their deterministic `.social.jpg` sibling;
    the page image remains the fallback until that sibling is backfilled.
    """
    concept = episode.get("concept", "Muffin Pan Recipe")

    # Extract recipe data from Monday stage
    monday = episode.get("stages", {}).get("monday", {})
    recipe = monday.get("recipe_data", {})
    title = sanitize_text(recipe.get("title", concept))
    description = sanitize_text(recipe.get("description", ""))
    if not description and not episode_integrity.episode_is_published(episode):
        # #7853: Marcus writes the description on Thursday; until then the
        # in-progress page says so. A published page never shows this:
        # Sunday refuses to publish without an intro.
        description = INTRO_PLACEHOLDER
    category = recipe.get("category", "savory").title()
    prep_time = recipe.get("prep_time", 15)
    cook_time = recipe.get("cook_time", 20)
    servings = recipe.get("servings", SIZES[pan_size_of(recipe)]["wells"])
    difficulty = recipe.get("difficulty", "medium").title()
    cuisine = str(recipe.get("cuisine", "")).strip()
    # Calories per serving. Optional and never defaulted — older episodes and
    # seed recipes predate the field, and a fabricated figure would be both
    # published as fact and mirrored into JSON-LD.
    try:
        raw_calories = recipe.get("calories")
        calories = int(raw_calories) if raw_calories is not None else None
    except (TypeError, ValueError):
        calories = None
    if calories is not None and calories <= 0:
        calories = None
    ingredients = recipe.get("ingredients", [])
    instructions = recipe.get("instructions", [])
    chef_notes = sanitize_text(recipe.get("chef_notes", ""))

    # Image — use provided URL, or fall back to the winner hero (then image_urls[0])
    if not image_url:
        image_url = _hero_image_url(episode)
    if image_url:
        image_url = _to_local_image_url(image_url)

    # #6755 — shared across the hero image and every gallery attachment so a
    # photo that recurs (or a slow variant-existence check) is only asked
    # about once per page render, not once per call site.
    variant_cache: dict[str, bool] = {}

    # Determine what stage we're at (for progressive rendering)
    completed_stages = [d for d in DAYS if episode.get("stages", {}).get(d, {}).get("status") == "complete"]
    is_published = "sunday" in completed_stages
    has_recipe = bool(ingredients and instructions)
    has_image = bool(image_url)

    # Render ingredients and instructions
    ingredients_html = ""
    for ing in ingredients:
        amount = ing.get("amount", "") if isinstance(ing, dict) else ""
        item = ing.get("item", str(ing)) if isinstance(ing, dict) else str(ing)
        notes = ing.get("notes", "") if isinstance(ing, dict) else ""
        text = f"{amount} {item}".strip()
        if notes:
            text += f" ({notes})"
        ingredients_html += f'<li>{html.escape(sanitize_text(text))}</li>\n'

    # Each step gets a stable `step-N` anchor so the HowToStep `url` in the
    # JSON-LD can point at the visible step it describes (Google flags steps
    # without a url).
    instructions_html = ""
    for i, step in enumerate(instructions):
        step_text = step if isinstance(step, str) else str(step)
        instructions_html += (
            f'<li id="step-{i + 1}">'
            f'<span class="instructions__num">{i + 1:02d}</span>'
            f'<span>{html.escape(sanitize_text(step_text))}</span></li>\n'
        )

    # Equipment: shown only when the baker stored a valid pan size. Recipes
    # published before the baker chose a pan carry none and render unchanged
    # (no standard-pan line is invented for them). pan_reason is internal.
    pan_size = pan_size_of(recipe)
    pan_label = SIZES[pan_size]["label"] if recipe.get("pan_size") == pan_size else ""
    equipment_html = ""
    if pan_label:
        equipment_html = f"""
            <div class="recipe-card__section">
                <h3 class="recipe-card__heading">Equipment</h3>
                <p>{html.escape(pan_label)}</p>
            </div>
"""

    # Image block — WebP is the preferred source, while a sized JPEG sibling
    # (#7185) is the fallback for browsers that cannot decode WebP at all —
    # once storage confirms it exists (scripts/backfill_image_variants.py
    # for already-published images); otherwise the raw PNG remains the
    # fallback exactly as before. The recipe hero is the one above-the-fold
    # image: load it eagerly and give it high fetch priority. Gallery/chat
    # images remain lazy in _render_chat_message.
    if has_image:
        fallback_url = image_url
        using_jpeg_fallback = _jpeg_fallback_available(image_url, variant_cache)
        if using_jpeg_fallback:
            fallback_url = _to_jpeg_fallback_url(image_url)
        escaped_fallback = html.escape(fallback_url)
        # The JPEG fallback is always encoded to JPEG_FALLBACK_DIMENSIONS
        # exactly (#7185 review round 3) — true by construction, so no
        # per-source computation, guess, or omission is needed here.
        dimensions = (
            _format_dimension_attrs(*JPEG_FALLBACK_DIMENSIONS)
            if using_jpeg_fallback
            else _intrinsic_image_attributes(fallback_url)
        )
        webp_srcset = _to_webp_srcset(image_url, variant_cache)
        if webp_srcset and webp_srcset != image_url:
            escaped_webp = html.escape(webp_srcset)
            # Hero fills .site-main (max-width 768px, 1.5rem side padding —
            # site.css) at every viewport, so sizes mirrors that container.
            image_block = (
                f'<picture>'
                f'<source srcset="{escaped_webp}" type="image/webp" '
                f'sizes="(max-width: 768px) 100vw, 720px">'
                f'<img src="{escaped_fallback}" '
                f'{dimensions} loading="eager" fetchpriority="high" decoding="async" '
                f'alt="{html.escape(title)}">'
                f'</picture>'
            )
        else:
            image_block = (
                f'<img src="{escaped_fallback}" '
                f'{dimensions} loading="eager" fetchpriority="high" decoding="async" '
                f'alt="{html.escape(title)}">'
            )
    else:
        image_block = '<div class="recipe-hero__image-placeholder">Photo coming Wednesday</div>'

    # Chef notes
    chef_notes_html = ""
    if chef_notes:
        chef_notes_html = f"""
            <div class="chef-notes">
                <h3 class="chef-notes__heading">Chef's Notes</h3>
                <p>{html.escape(chef_notes)}</p>
            </div>"""

    # Conversation section (feature-flagged; off entirely for seed recipes).
    # Also suppressed when the episode carries no dialogue at all: a finished
    # recipe that never got a conversation (W10 lemon-meringue) should not
    # render the "conversation hasn't started yet" placeholder as if it were
    # mid-week. With dialogue, the section renders as normal.
    has_dialogue = any(
        episode.get("stages", {}).get(d, {}).get("dialogue") for d in DAYS
    )
    show_bts = (
        with_conversation
        and has_dialogue
        and os.environ.get("ENABLE_BEHIND_THE_SCENES", "true").lower() != "false"
    )
    conversation_html = _render_conversation_section(episode, variant_cache) if show_bts else ""

    # Calorie stat — rendered only when the recipe actually carries a figure.
    # Google requires the JSON-LD nutrition value to match visible content, so
    # this block and ld_data["nutrition"] are gated on the same condition.
    calories_stat_html = ""
    if calories is not None:
        calories_stat_html = f"""
                <div class="recipe-card__stat">
                    <span class="recipe-card__stat-label">Calories (approx)</span>
                    <span class="recipe-card__stat-value">{calories} per serving</span>
                </div>"""

    # Recipe card — only show full card when we have ingredients
    recipe_card_html = ""
    if has_recipe:
        recipe_card_html = f"""
        <!-- THE RECIPE CARD -->
        <div id="recipe-card" class="recipe-card">
            <div class="recipe-card__meta">
                <div class="recipe-card__stat">
                    <span class="recipe-card__stat-label">Prep</span>
                    <span class="recipe-card__stat-value">{prep_time} mins</span>
                </div>
                <div class="recipe-card__stat">
                    <span class="recipe-card__stat-label">Cook</span>
                    <span class="recipe-card__stat-value">{cook_time} mins</span>
                </div>
                <div class="recipe-card__stat">
                    <span class="recipe-card__stat-label">Yield</span>
                    <span class="recipe-card__stat-value">{servings} servings</span>
                </div>
                <div class="recipe-card__stat">
                    <span class="recipe-card__stat-label">Difficulty</span>
                    <span class="recipe-card__stat-value">{html.escape(difficulty)}</span>
                </div>{calories_stat_html}
            </div>

            <div class="recipe-card__section">
                <h3 class="recipe-card__heading">Ingredients</h3>
                <ul class="ingredients">
                    {ingredients_html}
                </ul>
            </div>
{equipment_html}
            <div class="recipe-card__section recipe-card__section--bordered">
                <h3 class="recipe-card__heading">Instructions</h3>
                <ol class="instructions">
                    {instructions_html}
                </ol>
            </div>
{chef_notes_html}
        </div>"""

    # Progress indicator showing which days are done
    progress_dots = ""
    for day in DAYS:
        short = day[:3].title()
        done = day in completed_stages
        dot_class = "progress__dot progress__dot--done" if done else "progress__dot"
        progress_dots += f'<div class="progress__day"><div class="{dot_class}">{short[:2]}</div><p class="progress__label">{short}</p></div>\n'

    # Absolute image URL for og:image / twitter:image / JSON-LD — social
    # crawlers and Google both require absolute URLs, and Google requires
    # `image` for Recipe rich results at all.
    site_base = "https://muffinpanrecipes.com"
    abs_image_url = ""
    if image_url:
        # #7012: Google Images and Rich Results read ld_data["image"] directly -
        # there is no <picture> negotiation on this path, so a raw 1536px PNG here
        # is served to Google as-is. site_builder.py:333 already does this for the
        # catalog row; the page-schema path never got it.
        schema_image_url = _to_webp_url(image_url)
        abs_image_url = (
            schema_image_url
            if schema_image_url.startswith("http")
            else f"{site_base}{schema_image_url}"
        )
    requested_social_image_url = social_image_url or episode.get("social_image_url", "")
    social_image = _select_social_image_url(image_url, requested_social_image_url)
    abs_social_image_url = ""
    if social_image:
        abs_social_image_url = (
            social_image if social_image.startswith("http") else f"{site_base}{social_image}"
        )

    # Canonical URL. The same rendered HTML serves /this-week, /episodes/{id},
    # and /recipes/{slug} — once published, the recipe URL is the canonical
    # home, so it is what the <link rel="canonical">, og:url, and the JSON-LD
    # HowToStep anchors all point at. For cron recipes the serving slug is
    # slugify(title); seed recipes are served under a hand-chosen catalog slug
    # that can differ from the title (e.g. "classic-blueberry-muffins" vs title
    # "Classic Blueberry Muffin Tops"), so the caller passes the real serving
    # slug — re-deriving from the title would point the canonical at a 404.
    serve_slug = canonical_slug or slugify(title)
    canonical_url = f"{site_base}/recipes/{serve_slug}"

    # JSON-LD (only on published pages with full recipe data)
    json_ld_html = ""
    if is_published and has_recipe:
        ld_ingredients = [
            f"{ing.get('amount', '')} {ing.get('item', '')}".strip()
            if isinstance(ing, dict) else str(ing)
            for ing in ingredients
        ]
        try:
            total_minutes = int(prep_time) + int(cook_time)
        except (TypeError, ValueError):
            total_minutes = None
        published_at = str(episode.get("published_at") or "")[:10]
        ld_data = {
            "@context": "https://schema.org/",
            "@type": "Recipe",
            "name": title,
            "description": description,
            "author": {"@type": "Organization", "name": "Muffin Pan Recipes"},
            "prepTime": f"PT{prep_time}M",
            "cookTime": f"PT{cook_time}M",
            "recipeYield": f"{servings} servings",
            "recipeCategory": category,
            "keywords": f"muffin pan, muffin tin, {category.lower()}",
            "recipeIngredient": ld_ingredients,
            "recipeInstructions": [
                {
                    "@type": "HowToStep",
                    "name": _step_name(str(s), i),
                    "text": str(s),
                    "url": f"{canonical_url}#step-{i + 1}",
                }
                for i, s in enumerate(instructions)
            ],
        }
        if abs_image_url:
            ld_data["image"] = [abs_image_url]
        if pan_label:
            ld_data["tool"] = [{"@type": "HowToTool", "name": pan_label}]
        if cuisine:
            # Honest cuisine when the recipe declares one; omit otherwise
            # rather than assert a blanket "American" (Google treats
            # recipeCuisine as optional).
            ld_data["recipeCuisine"] = cuisine
        if total_minutes is not None:
            ld_data["totalTime"] = f"PT{total_minutes}M"
        if published_at:
            ld_data["datePublished"] = published_at
        if calories is not None:
            # Mirrors the visible "Calories (approx)" stat — never emitted
            # without it, per Google's match-the-page requirement.
            ld_data["nutrition"] = {
                "@type": "NutritionInformation",
                "calories": f"{calories} calories",
            }
        ld_json = json.dumps(ld_data)
        json_ld_html = f'<script type="application/ld+json">{ld_json}</script>'

    # Status banner for in-progress episodes
    status_banner = ""
    if not is_published:
        current_day = completed_stages[-1].title() if completed_stages else "Starting"
        status_banner = f"""
        <div class="status-banner">
            <p><span class="status-banner__label">In Progress</span> &mdash; Last updated: {html.escape(current_day)}</p>
        </div>"""

    title_escaped = html.escape(title)
    desc_escaped = html.escape(description)
    seo_description_escaped = html.escape(_seo_description(description))

    # Canonical + social meta (canonical_url computed above, alongside the
    # JSON-LD that shares it). Only published pages get a canonical — the
    # transient URLs shouldn't compete with the recipe's permanent home.
    seo_meta = ""
    if is_published and has_recipe:
        seo_meta += (
            f'<link rel="canonical" href="{canonical_url}">\n'
            f'    <meta property="og:url" content="{canonical_url}">\n'
        )
    seo_meta += (
        f'    <meta name="twitter:card" content="summary_large_image">\n'
        f'    <meta name="twitter:title" content="{title_escaped} | Muffin Pan Recipes">\n'
        f'    <meta name="twitter:description" content="{seo_description_escaped}">\n'
    )
    if abs_social_image_url:
        seo_meta += (
            f'    <meta property="og:image" content="{abs_social_image_url}">\n'
            f'    <meta name="twitter:image" content="{abs_social_image_url}">\n'
        )

    bts_jump = ""
    bts_section = ""
    if show_bts:
        bts_jump = '<a href="#behind-the-scenes" class="bts-jump">Jump to Behind the Scenes</a>'
        bts_section = f"""<!-- BEHIND THE SCENES -->
        <div id="behind-the-scenes" class="bts">
            <div class="bts__head">
                <p class="page-head__eyebrow">Behind the Scenes</p>
                <h2 class="bts__title">How This Recipe Was Made</h2>
                <p class="bts__sub">Follow the creative team's conversation as they developed, photographed, and published this recipe.</p>
            </div>

            <div class="progress">
                {progress_dots}
            </div>

            <div class="team">
                <div class="team__member">
                    <div class="avatar avatar-margaret avatar--roster">MC</div>
                    <p class="team__name">Margaret</p>
                    <p class="team__role">Head Baker</p>
                </div>
                <div class="team__member">
                    <div class="avatar avatar-marcus avatar--roster">MR</div>
                    <p class="team__name">Marcus</p>
                    <p class="team__role">Copywriter</p>
                </div>
                <div class="team__member">
                    <div class="avatar avatar-steph avatar--roster">SW</div>
                    <p class="team__name">Steph</p>
                    <p class="team__role">Project Manager</p>
                </div>
                <div class="team__member">
                    <div class="avatar avatar-julian avatar--roster">JT</div>
                    <p class="team__name">Julian</p>
                    <p class="team__role">Art Director</p>
                </div>
                <div class="team__member">
                    <div class="avatar avatar-devon avatar--roster">DP</div>
                    <p class="team__name">Devon</p>
                    <p class="team__role">Site Architect</p>
                </div>
                <div class="team__member">
                    <div class="avatar avatar-ria avatar--roster">RC</div>
                    <p class="team__name">Ria</p>
                    <p class="team__role">Social Media Manager</p>
                </div>
            </div>

{conversation_html}
        </div>"""

    # Crawlable internal links: deterministic related recipes in the footer.
    related_catalog = catalog if catalog is not None else _load_catalog_safe()
    related_block_html = _related_block_html(
        build_related_recipes(related_catalog, serve_slug, category)
    )

    # BreadcrumbList JSON-LD (Home > Recipes > this recipe) — a second ld+json
    # block, emitted only for real published recipe pages. Kept after the Recipe
    # block in <head> so the Recipe schema stays the first ld+json block.
    breadcrumb_ld_html = ""
    if is_published and has_recipe:
        breadcrumb = {
            "@context": "https://schema.org",
            "@type": "BreadcrumbList",
            "itemListElement": [
                {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{site_base}/"},
                {"@type": "ListItem", "position": 2, "name": "Recipes", "item": f"{site_base}/recipes"},
                {"@type": "ListItem", "position": 3, "name": title},
            ],
        }
        breadcrumb_ld_html = f'<script type="application/ld+json">{json.dumps(breadcrumb)}</script>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    {GA4_TAG}
    {CLARITY_TAG}
    <meta name="description" content="{seo_description_escaped}">
    <title>{title_escaped} | Muffin Pan Recipes</title>
    <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>&#x1f9c1;</text></svg>">

    <meta property="og:type" content="article">
    <meta property="og:title" content="{title_escaped} | Muffin Pan Recipes">
    <meta property="og:description" content="{seo_description_escaped}">
    {seo_meta}

    <link rel="stylesheet" href="/assets/site.css">
    {json_ld_html}
    {breadcrumb_ld_html}
</head>
<body>

    <nav class="site-nav">
        <a href="/" class="site-nav__back">
            <svg xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24" stroke="currentColor">
                <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 19l-7-7m0 0l7-7m-7 7h18" />
            </svg>
            Return to Library
        </a>
    </nav>

    <main class="site-main">

        {status_banner}

        <!-- HERO SECTION -->
        <div class="recipe-hero">
            <p class="recipe-hero__category">{html.escape(category)}</p>
            <h1 class="recipe-hero__title">{title_escaped}</h1>
            <div class="recipe-hero__image">
                {image_block}
            </div>

            {bts_jump}
        </div>

        <!-- EDITORIAL INTRO -->
        <div class="editorial">
            <h2 class="editorial__heading">Why Muffin Pans?</h2>
            <p class="editorial__lead">{desc_escaped}</p>
        </div>

{recipe_card_html}

        {bts_section}

        <!-- FOOTER NAVIGATION -->
        <div class="explore-more">
            <a href="/">
                Explore more Muffin Pan Masterpieces &rarr;
            </a>
        </div>
    </main>
{related_block_html}
    <footer class="site-footer">
        <p class="site-footer__motto">The struggle is the story.</p>
        <p class="site-footer__copy"><a href="/about">About</a> &middot; <a href="/privacy">Privacy</a> &middot; &copy; 2026 Muffin Pan Recipes</p>
    </footer>

</body>
</html>
"""


def render_seed_recipe_page(
    recipe_data: dict,
    image_url: str = "",
    slug: str = "",
    *,
    catalog: Optional[list] = None,
) -> str:
    """Render one of the original seed recipes through the shared renderer.

    The 10 launch recipes used to be hand-coded static HTML — a second
    source of truth that drifted from the renderer (it's what let the
    Google structured-data gap hide). They are now plain recipe_data
    (src/seed_recipes.json) wrapped in a minimal already-published episode
    so a single template produces every recipe page. No dialogue exists,
    so the behind-the-scenes section is suppressed.

    `slug` is the catalog slug the page is served under; it sets the
    canonical/og:url so they don't re-derive a different slug from the title.
    """
    episode = {
        "concept": recipe_data.get("title", "Muffin Pan Recipe"),
        "image_urls": [image_url] if image_url else [],
        "stages": {
            "monday": {"status": "complete", "recipe_data": recipe_data},
            "sunday": {"status": "complete"},
        },
    }
    return render_episode_page(
        episode,
        with_conversation=False,
        canonical_slug=slug or None,
        catalog=catalog,
    )




def _catalog_image_key(image_url: str) -> str:
    """Return a stable image identity across blob CDN, rewrites, PNG, and WebP."""
    if not image_url:
        return ""
    key = str(image_url).strip().lower()
    key = key.split("?", 1)[0].split("#", 1)[0]
    key = _VERCEL_RANDOM_SUFFIX_RE.sub(".png", key)
    if "/blob-images/" in key:
        key = key.split("/blob-images/", 1)[1]
    elif "/images/" in key:
        key = key.split("/images/", 1)[1]
    stem, ext = os.path.splitext(key)
    if ext in {".png", ".webp", ".jpg", ".jpeg"}:
        key = stem
    return key.strip("/")


def _normalize_catalog_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(_normalize_catalog_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(
            f"{key}:{_normalize_catalog_text(value[key])}"
            for key in sorted(value)
        )
    return re.sub(r"\s+", " ", str(value)).strip().lower()


def _catalog_body_key(entry: dict) -> str:
    ingredients = _normalize_catalog_text(entry.get("ingredients"))
    instructions = _normalize_catalog_text(entry.get("instructions"))
    description = _normalize_catalog_text(entry.get("description"))
    if not ingredients and not instructions:
        return ""
    return "\n".join([description, ingredients, instructions]).strip()


def _catalog_duplicate_reason(new_entry: dict, existing_entry: dict) -> str | None:
    if new_entry.get("slug") and new_entry.get("slug") == existing_entry.get("slug"):
        return f"slug={new_entry['slug']}"

    for key in ("recipe_id", "episode_id"):
        new_value = str(new_entry.get(key) or "").strip()
        existing_value = str(existing_entry.get(key) or "").strip()
        if new_value and new_value == existing_value:
            return f"{key}={new_value}"

    new_image = _catalog_image_key(str(new_entry.get("image") or ""))
    existing_image = _catalog_image_key(str(existing_entry.get("image") or ""))
    if new_image and new_image == existing_image:
        return f"image={new_image}"

    new_body = _catalog_body_key(new_entry)
    existing_body = _catalog_body_key(existing_entry)
    if new_body and new_body == existing_body:
        return "recipe body"

    return None


def catalog_publication_operation_id(episode: dict) -> str:
    """Return the single deterministic Sunday whole-catalog operation ID."""
    episode_id = str(episode.get("episode_id") or "")
    return f"sunday:{episode_id}:{catalog_slug(episode)}"


def publish_recipe_to_catalog(episode: dict) -> str | None:
    """Add the finished recipe to recipes.json and upload to blob.

    Called by Sunday cron after publish. Prepends the new recipe to the list
    so it becomes the featured recipe (recipes[0]) on the main page.
    Returns the blob URL, or None when the recipe is already in the catalog
    or the upload failed.

    Raises when the live catalog cannot be read, is corrupt, or is absent from
    the production namespace (#7833). Those used to re-seed the catalog from
    src/recipes.json and overwrite pages/recipes.json, erasing every recipe
    published to Blob since the last deploy. Raising sends the publish down
    _complete_static_source_handoff's failure path: retry marker, Discord
    alert, 500, and the live catalog untouched.
    """
    monday = episode.get("stages", {}).get("monday", {})
    recipe = monday.get("recipe_data", {})
    title = clean_title(recipe.get("title", ""))
    if not title:
        logger.warning("No recipe title — skipping catalog publish")
        return None

    slug = catalog_slug(episode)
    operation_id = catalog_publication_operation_id(episode)

    # Build the hero image URL using /blob-images/ rewrite. Store the
    # WebP variant in the catalog so the index page loads ~5% of the PNG
    # weight for all 6 cron-generated recipes (#5251). Modern browsers
    # (96%+) support WebP natively; the 4% that don't fall through the
    # existing onerror handler in src/index.html.
    # #6965: follow the PINNED hero, not image_urls[0]. image_urls[0] is always
    # round_1/macro_closeup, so every catalog card showed the macro shot even when
    # a different variant won (W27-W31 were overhead_flatlay, W32-W36
    # hero_threequarter). Since 2026-09-05 (55c5ce2) every episode carries
    # hero_image_url. Forward-only: episodes without one keep image_urls[0], which
    # leaves the 25 existing rows byte-identical.
    image_url = ""
    pinned_hero = str(episode.get("hero_image_url") or "").strip()
    image_urls = episode.get("image_urls", [])
    if pinned_hero:
        image_url = _to_webp_url(_to_local_image_url(pinned_hero))
    elif image_urls:
        image_url = _to_webp_url(_to_local_image_url(image_urls[0]))

    # Build ingredients as flat strings (matching existing recipes.json format)
    ingredients = [ingredient_text(ing) for ing in recipe.get("ingredients", [])]

    instructions = [
        s if isinstance(s, str) else str(s)
        for s in recipe.get("instructions", [])
    ]

    image_width, image_height = _image_dimensions(image_url) if image_url else (0, 0)
    new_entry = {
        "slug": slug,
        "title": title,
        "episode_id": episode.get("episode_id", ""),
        "recipe_id": episode.get("recipe_id", ""),
        "category": recipe.get("category", "Savory").title(),
        "cuisine": str(recipe.get("cuisine", "")).strip(),
        "image": image_url,
        "image_width": image_width,
        "image_height": image_height,
        "description": recipe.get("description", ""),
        "prep": f"{recipe.get('prep_time', 15)} mins",
        "cook": f"{recipe.get('cook_time', 20)} mins",
        "yield": f"{recipe.get('servings', SIZES[pan_size_of(recipe)]['wells'])} servings",
        "ingredients": ingredients,
        "instructions": instructions,
    }

    # Load the live catalog. A failed read raises PageReadError out of
    # load_page; only None means the blob is genuinely absent (#7833).
    from backend.utils.catalog import CatalogUnavailableError

    # The cross-runtime claim serialises writers, but a warm runtime can still
    # retain a pre-claim body in its process cache. Always read the current
    # metadata/ETag-verified catalog after claiming. A same-operation retry
    # may only finish an earlier claim after authoritative proof that its exact
    # catalog row already landed; it never acquires concurrent write ownership.
    try:
        operation = catalog_publication.claim(storage, operation_id)
    except catalog_publication.CatalogPublicationConflict as conflict:
        try:
            active = catalog_publication.active_claim(storage, operation_id)
        except catalog_publication.CatalogPublicationConflict:
            raise conflict from None
        landed_json = storage.load_page_verified("pages/recipes.json")
        landed = json.loads(landed_json) if landed_json else None
        if isinstance(landed, dict) and any(
            isinstance(entry, dict) and _catalog_duplicate_reason(new_entry, entry)
            for entry in landed.get("recipes", [])
        ):
            catalog_publication.complete(storage, active)
            return None
        raise
    try:
        catalog_json = storage.load_page_verified("pages/recipes.json")
    except Exception as exc:
        catalog_publication.abort(storage, operation, reason=type(exc).__name__)
        raise
    if catalog_json is None:
        if not storage.prefix:
            catalog_publication.abort(storage, operation, reason="catalog_absent")
            # Production's first run was 2026-03-15 (#5055). An absent live
            # catalog now means a misrouted read (RUNBOOK INCIDENT 1) or a
            # deleted blob, and src/recipes.json is only the catalog as of the
            # last deploy. Seeding from it would publish success over a
            # rolled-back catalog, so stop for a human instead.
            raise CatalogUnavailableError(
                "live catalog pages/recipes.json is absent; refusing to seed it "
                "from src/recipes.json. Restore the catalog blob, then re-fire "
                "/api/cron/sunday."
            )
        # Test namespace (test/ prefix, wiped by run_full_week.py --cleanup):
        # absence is the normal first run and the write cannot reach the
        # production catalog.
        static_path = os.path.join(os.path.dirname(__file__), "..", "..", "src", "recipes.json")
        with open(static_path, encoding="utf-8") as f:
            catalog_json = f.read()
        logger.info(f"Seeding test catalog {storage.prefix}pages/recipes.json from src/recipes.json")
    try:
        catalog = json.loads(catalog_json)
    except json.JSONDecodeError as e:
        catalog_publication.abort(storage, operation, reason="catalog_invalid_json")
        raise CatalogUnavailableError(
            f"catalog pages/recipes.json is not valid JSON; refusing to overwrite it: {e}"
        ) from e
    if not isinstance(catalog, dict) or not isinstance(catalog.get("recipes"), list):
        catalog_publication.abort(storage, operation, reason="catalog_invalid_shape")
        raise CatalogUnavailableError(
            "catalog pages/recipes.json is malformed (expected an object with a "
            "'recipes' list); refusing to overwrite it"
        )

    # Don't add duplicates (idempotent re-run and Sunday re-fire defense).
    for existing_entry in catalog.get("recipes", []):
        reason = _catalog_duplicate_reason(new_entry, existing_entry)
        if reason:
            logger.info(f"Recipe '{slug}' already in catalog ({reason}) — skipping")
            catalog_publication.complete(storage, operation)
            return None

    # Prepend new recipe (becomes featured)
    catalog["recipes"].insert(0, new_entry)

    # Upload. A write failure retains the historical fail-closed None contract,
    # but claim completion is deliberately outside this catch: once the body
    # was written, losing the completion receipt must propagate so the caller
    # cannot accept catalog presence while the global claim remains stranded.
    try:
        content = json.dumps(catalog, indent=2)
        url = storage.save_page("pages/recipes.json", content)
    # governance: allow-silent SF002: sole caller _publish_sunday_sources raises "Recipe catalog write did not complete" on None unless the catalog already holds the episode
    except Exception as e:
        logger.error(f"Failed to publish recipe catalog: {e}")
        # A Blob PUT can land before its client sees a timeout. Confirm through
        # the metadata/ETag-verified reader; if this exact entry landed, finish
        # the claim so the caller cannot accept the body while stranding every
        # later catalog publisher. Any unreadable or mismatched body retains
        # the claim for age-gated operator release. A later same-operation
        # retry may complete it only after authoritative proof the row landed.
        try:
            landed_json = storage.load_page_verified("pages/recipes.json")
            landed = json.loads(landed_json) if landed_json else None
        except Exception:
            return None
        if isinstance(landed, dict) and any(
            isinstance(entry, dict) and _catalog_duplicate_reason(new_entry, entry)
            for entry in landed.get("recipes", [])
        ):
            catalog_publication.complete(storage, operation)
        return None
    catalog_publication.complete(storage, operation)
    logger.info(f"Published recipe '{slug}' to catalog ({len(catalog['recipes'])} total)")
    return url


def mark_latest_published() -> None:
    """Write the homepage's "published" marker to pages/latest.json: the
    week's recipe is now the Featured hero, so the teaser (and any
    week_off_note) steps aside. Raises on a storage failure; callers decide
    whether that is fatal."""
    storage.save_page("pages/latest.json", json.dumps({"status": "published"}))
    logger.info("Cleared teaser: Sunday published, recipe is now Featured hero")


def _week_off_note_still_true(episode: dict) -> dict | None:
    """The episode's week_off_note if it is still true at write time, else
    None (#7630).

    The note was decided earlier (Monday's cron); a late publish of the
    missed week can land since then. A late publish does not clear the note
    itself (Erik, 2026-10-05, option c), so this re-check is what drops it:
    every stage's write re-checks, so a stale note cannot survive past the
    successor week's next stage. A note about the episode's own week (its
    Sunday refusal) is true while it has not published. A failed or stale
    read keeps the note as decided: that decision came from a verified read
    too, and acting on a stale copy could drop a note that is still true.
    """
    note = episode.get("week_off_note")
    if not isinstance(note, dict):
        return None
    missed = note.get("missed_week")
    if missed == episode.get("episode_id"):
        return None if episode_integrity.episode_is_published(episode) else note
    try:
        missed_episode = storage.load_episode_verified(missed)
    except Exception as exc:  # noqa: BLE001 - keep the cron-time decision
        logger.warning(f"week_off_note recheck skipped for {missed}: {type(exc).__name__}: {exc}")
        return note
    return note if episode_integrity.week_off_note_due(missed_episode) else None


def upload_latest_json(episode: dict) -> bool:
    """Write the homepage teaser file pages/latest.json for `episode`.
    Returns False (writing nothing) for any episode that is not the current
    ISO week. Raises on a storage failure.

    Split out of regenerate_and_upload so Monday can publish its week-off
    decision before the rest of the stage runs (#7630): a Monday that then
    failed used to leave the note off the homepage entirely.
    """
    episode_id = episode.get("episode_id", "unknown")
    # Upload teaser JSON for main page.
    # Once Sunday publishes, the recipe becomes the homepage Featured hero
    # (top of recipes.json), so the teaser must step aside to avoid the
    # same recipe appearing twice. Frontend hides on missing title.
    #
    # pages/latest.json is GLOBAL and belongs to the CURRENT ISO week
    # only (#7630 — Codex review of 2d0567b/6b86ede). Every caller here
    # runs against whatever episode it was handed, and that is not
    # always the current week: a manual force=true re-fire or publish of
    # an OLDER (or a not-yet-current) week still renders and uploads THAT
    # episode's own page (regenerate_and_upload), but must never replace the live homepage
    # teaser with stale or premature content, and a late publish of an
    # older week must not silently claim the current week's spot either.
    # The invariant lives here, once, rather than in every caller: write
    # nothing — no teaser, no published marker — for
    # any episode that isn't the current week. health_check's
    # current-week teaser check is unaffected either way, since it only
    # ever reads whatever the CURRENT week last legitimately wrote.
    if episode_id != episode_integrity.current_episode_id():
        logger.info(
            f"Skipped pages/latest.json for {episode_id}: not the "
            f"current ISO week — its own page was still rendered above."
        )
        return False

    # week_off_note (#7630): a "kitchen took the week off" note that
    # cron_routes._apply_week_off_note (Monday) or cron_sunday's own
    # refuse-to-publish path stamps onto `episode` when the PREVIOUS
    # week never published. It is decided at cron time, never here or
    # on the read path — this just forwards whatever is already on
    # `episode` into whichever pages/latest.json shape this call
    # writes. The published branch below never looks at it, which is
    # what clears the note the moment a week actually publishes.
    sunday_complete = episode.get("stages", {}).get("sunday", {}).get("status") == "complete"
    week_off_note = _week_off_note_still_true(episode)
    if sunday_complete:
        mark_latest_published()
    else:
        teaser = get_latest_teaser(episode)
        if teaser:
            teaser["page_url"] = "/this-week"
            if week_off_note:
                teaser["week_off_note"] = week_off_note
            teaser_json = json.dumps(teaser)
            storage.save_page("pages/latest.json", teaser_json)
            logger.info(f"Uploaded teaser: {teaser.get('title', '?')}")
        elif week_off_note:
            # No dialogue yet to build a normal teaser from (e.g. right
            # after Sunday's own refuse-to-publish path fires before any
            # dialogue exists for a brand new week), but the note itself
            # must still reach the homepage. episode_id keeps this
            # consistent with health_check's teaser check, which expects
            # it in every non-"published" state.
            storage.save_page(
                "pages/latest.json",
                json.dumps({"episode_id": episode_id, "week_off_note": week_off_note}),
            )
            logger.info("Uploaded week_off_note with no teaser content available")
        else:
            # Neither a teaser nor a note: still write, so a note (or
            # teaser) from an earlier write can never outlive the state
            # that produced it (Codex round 6 on #7630). No title means
            # the homepage shows nothing; episode_id keeps health_check's
            # current-week teaser check passing.
            storage.save_page("pages/latest.json", json.dumps({"episode_id": episode_id}))
            logger.info("Cleared teaser: no teaser content or week_off_note yet")
    return True


def regenerate_and_upload(episode: dict, *, strict: bool = False) -> str | None:
    """Regenerate the episode page HTML and teaser JSON, upload both to blob.

    Called after each cron stage. Returns the page URL, or None on failure when
    ``strict`` is False. Also uploads a teaser JSON at pages/latest.json for the
    main page to fetch.

    Mid-week a failed re-render is genuinely non-fatal: the stored page simply
    does not grow that day and the next stage rewrites it from the same episode
    JSON, so the default stays fail-open to avoid paging on a transient blip.

    Sunday is different. Sunday's write is what readers land on, so the Sunday
    handler passes ``strict=True`` and a failure raises instead of returning
    None. Better to miss an update and leave last week's site standing than to
    report a successful publish over a page that was never written.
    """
    episode_id = episode.get("episode_id", "unknown")

    try:
        # 1. Render and upload the episode page (hero derived from the winner)
        page_html = render_episode_page(episode)
        pathname = f"pages/{episode_id}/index.html"
        url = storage.save_page(pathname, page_html)
        logger.info(f"Uploaded episode page: {pathname} ({len(page_html)} bytes)")

        # 2. Upload teaser JSON for the main page (current week only).
        upload_latest_json(episode)

        return url
    # governance: allow-silent SF002: documented contract; Sunday passes strict=True and re-raises, mid-week stages tolerate a missed re-render because the next stage rewrites the page
    except Exception as e:
        logger.error(f"Failed to regenerate episode page for {episode_id}: {e}")
        if strict:
            raise
        return None


def get_latest_teaser(episode: dict) -> dict | None:
    """Extract teaser data for the main page from the current episode.

    Returns a dict with title, latest_message, episode_id, stage, or None.
    """
    episode_id = episode.get("episode_id", "unknown")
    concept = episode.get("concept", "")

    monday = episode.get("stages", {}).get("monday", {})
    recipe = monday.get("recipe_data", {})
    title = recipe.get("title", concept)

    # Find the latest dialogue message
    latest_msg = None
    latest_stage = None
    for day in DAYS:
        stage = episode.get("stages", {}).get(day, {})
        dialogue = stage.get("dialogue", [])
        if dialogue:
            latest_msg = dialogue[-1]
            latest_stage = day

    if not latest_msg:
        return None

    char_name = latest_msg.get("character", "")
    message = latest_msg.get("message", "")
    info = _char_info(char_name)

    return {
        "episode_id": episode_id,
        "title": title,
        "stage": latest_stage,
        "stage_label": STAGE_LABELS.get(latest_stage or "", ""),
        "character": char_name,
        "character_slug": info["slug"],
        "character_initials": info["initials"],
        "message_preview": message[:200] + ("..." if len(message) > 200 else ""),
    }
