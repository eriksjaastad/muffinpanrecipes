"""Microsoft Clarity must reach every public page, stay cookieless, stay off
admin pages, be allowed by the CSP, and be disclosed on /privacy (#117047473621594112)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from backend.admin import episode_routes
from backend.publishing.analytics import (
    CLARITY_LOADER_SIGNATURE,
    CLARITY_PROJECT_ID,
    CLARITY_TAG,
    ensure_clarity_tag,
)
from backend.publishing.episode_renderer import render_episode_page
from backend.publishing.static_renderer import (
    render_home,
    render_placeholder_page,
    render_privacy_page,
    render_recipes_index,
)
from tests.test_seo import _published_episode

ROOT = Path(__file__).resolve().parents[1]
COMMITTED_PUBLIC_HTML = sorted((ROOT / "src").rglob("*.html")) + [ROOT / "privacy" / "index.html"]


def _vercel_csp() -> str:
    routes = json.loads((ROOT / "vercel.json").read_text())["routes"]
    return next(
        r["headers"]["Content-Security-Policy"]
        for r in routes
        if "Content-Security-Policy" in r.get("headers", {})
    )


def _sources(csp: str, directive: str) -> list[str]:
    for part in csp.split(";"):
        name, *sources = part.split()
        if name == directive:
            return sources
    raise AssertionError(f"CSP has no {directive}")


def _assert_tag_in_head(html: str, where: str) -> None:
    assert html.count(CLARITY_TAG) == 1, f"{where}: Clarity tag must appear exactly once"
    assert html.index(CLARITY_TAG) < html.index("</head>"), f"{where}: Clarity tag must load in <head>"


def test_tag_loads_project_and_denies_consent() -> None:
    """Denied consentv2 keeps Clarity in its no-cookie, per-page-view mode."""
    assert 't.src="https://www.clarity.ms/tag/"+i' in CLARITY_TAG
    assert f'"clarity", "script", "{CLARITY_PROJECT_ID}"' in CLARITY_TAG
    assert CLARITY_PROJECT_ID == "zkh9rstfxq"
    assert 'window.clarity("consentv2", {ad_Storage: "denied", analytics_Storage: "denied"})' in CLARITY_TAG


def test_every_rendered_public_page_carries_clarity_once() -> None:
    pages = {
        "home": render_home([]),
        "recipes index": render_recipes_index([]),
        "episode page": render_episode_page(_published_episode()),
        "static placeholder": render_placeholder_page("2026-W45"),
        "this-week placeholder": episode_routes._placeholder_page("2026-W45"),
        "privacy": render_privacy_page(),
    }
    for where, html in pages.items():
        _assert_tag_in_head(html, where)


def test_every_committed_public_page_carries_clarity_once() -> None:
    assert len(COMMITTED_PUBLIC_HTML) > 40
    for path in COMMITTED_PUBLIC_HTML:
        _assert_tag_in_head(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))


def test_legacy_public_page_gets_clarity_at_read_time() -> None:
    legacy = (
        "<html><head><title>Old recipe</title></head>"
        f"<body>Project reference: {CLARITY_PROJECT_ID}</body></html>"
    )
    tagged = ensure_clarity_tag(legacy)
    _assert_tag_in_head(tagged, "legacy page")
    assert "<title>Old recipe</title>" in tagged
    assert ensure_clarity_tag(tagged) == tagged


def test_reformatted_legacy_clarity_loader_is_not_duplicated() -> None:
    legacy = f"""<html><head><script>
      const clarityLoader = {CLARITY_LOADER_SIGNATURE!r};
    </script></head><body>Old recipe</body></html>"""
    assert ensure_clarity_tag(legacy) == legacy
    assert legacy.count(CLARITY_LOADER_SIGNATURE) == 1


def test_recipe_not_found_routes_carry_clarity_once(monkeypatch) -> None:
    monkeypatch.setattr(episode_routes.storage, "load_page", lambda _key: None)
    for route in (episode_routes.recipe_page, episode_routes.recipe_page_rewritten_path):
        response = asyncio.run(route("no-such-recipe"))
        assert response.status_code == 404
        _assert_tag_in_head(bytes(response.body).decode(), route.__name__)


def test_legacy_page_without_head_is_preserved(caplog) -> None:
    legacy = "<html><body>old recipe</body></html>"
    assert ensure_clarity_tag(legacy) == legacy
    assert any("Clarity tag not injected" in record.getMessage() for record in caplog.records)


def test_admin_templates_do_not_carry_clarity() -> None:
    templates = ROOT / "backend" / "admin" / "templates"
    tagged = [p.name for p in templates.glob("*.html") if "clarity" in p.read_text().lower()]
    assert tagged == []


def test_vercel_csp_allows_clarity_loader_and_collection() -> None:
    """Microsoft's documented hosts: *.clarity.ms (loader and collector) and c.bing.com."""
    csp = _vercel_csp()
    assert "https://*.clarity.ms" in _sources(csp, "script-src")
    for directive in ("connect-src", "img-src"):
        sources = _sources(csp, directive)
        assert "https://*.clarity.ms" in sources and "https://c.bing.com" in sources, directive


def test_local_lambda_csp_matches_vercel(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.delenv("VERCEL_ENV", raising=False)
    # backend.admin.app builds an app (and its OAuth client) at import time.
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    from backend.admin.app import create_admin_app

    with TestClient(create_admin_app()) as client:
        local = client.get("/health").headers["content-security-policy"]
    assert local == _vercel_csp()


def test_privacy_page_discloses_clarity() -> None:
    page = render_privacy_page()
    for phrase in (
        "Microsoft Clarity records how visitors interact with public pages",
        "clicks, scrolling, mouse movement, and page navigation",
        "heatmaps and session recordings",
        "Strict masking",
        "Clarity runs without cookies on this site",
        "Microsoft processes the masked Clarity interaction data",
        "playback data for 30 days",
        "A randomly selected sample of recordings",
        "heatmap and click data may be kept for up to 9 months",
        "a content blocker that blocks clarity.ms stops Clarity",
    ):
        assert phrase in page, phrase
    assert (ROOT / "src" / "privacy.html").read_text(encoding="utf-8") == page
