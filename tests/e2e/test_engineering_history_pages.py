"""Browser check for the draft engineering-history pages (#9131).

Static provenance and privacy checks live in tests/test_engineering_history_pages.py.
"""

from __future__ import annotations

import functools
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, expect

SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.fixture
def site_url():
    """Serve src/ on localhost, as the static host serves it."""

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, _format, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(SRC)))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_public_story_pages_render_friendly_structure_and_stay_out_of_navigation(
    page: Page, site_url: str
) -> None:
    """In a real browser: each page has its reader-facing headline and section
    sequence, no internal source ledger is visible, and the About page links
    nowhere into the draft engineering pages. Off-site requests are aborted."""

    def local_only(route: Route) -> None:
        if route.request.url.startswith(site_url):
            route.continue_()
        else:
            route.abort()

    page.route("**/*", local_only)
    expected = {
        "/about.html": ("One muffin pan.Six opinions.", "h2.about-heading", [
            "From a loose idea to twelve little servings",
            "Because a good constraint makes better ideas",
            "The people who have to agree by Sunday",
            "Read the recipe. Stay for the argument.",
        ]),
        "/engineering/from-six-voices-to-one-author/index.html": ("From six voices to one author", "main h2", [
            "The architecture was charming",
            "The name-strip test",
            "The smaller system",
        ]),
        "/engineering/index.html": ("A bakery sitcom with a deployment pipeline", "main h2", [
            "Seven days, four layers, one finished page",
            "The recipe grows one decision at a time",
            "Start with the voices",
        ]),
    }
    for path, (title, heading_selector, headings) in expected.items():
        page.goto(site_url + path, wait_until="domcontentloaded")
        expect(page.locator("h1")).to_have_text(title)
        assert page.locator(heading_selector).all_inner_texts()[: len(headings)] == headings, path
        expect(page.locator(".source-note")).to_have_count(0)
        expect(page.get_by_text("Sources:", exact=False)).to_have_count(0)
        if path == "/engineering/index.html":
            expect(page.locator(".engineering-list__status").first).to_have_text("Field note")

    page.goto(
        site_url + "/engineering/from-six-voices-to-one-author/index.html",
        wait_until="domcontentloaded",
    )
    assert page.locator(".story-next h2").evaluate(
        "element => getComputedStyle(element).marginTop"
    ) == "8px"
    assert page.locator(".about-disclosure__title").evaluate(
        "element => getComputedStyle(element).marginTop"
    ) == "0px"

    page.goto(site_url + "/about.html", wait_until="domcontentloaded")
    expect(page.locator(".about-team h3")).to_have_count(6)
    expect(page.locator(".about-team h2")).to_have_count(0)
    expect(page.locator('a[href^="/engineering"]')).to_have_count(1)
