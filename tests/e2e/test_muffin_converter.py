"""Browser tests for /muffin-converter: the page's own form wiring (#9226).

Serves the real src/ files from a local ThreadingHTTPServer, the same pattern as
test_homepage_hero.py, and aborts every other origin (the page loads GTM and
Clarity). Run with scripts/test_browser.sh.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "src" / "assets"

INPUT_IDS = ["pan-length", "pan-width", "pan-depth", "loaf-oven", "loaf-minutes"]


@pytest.fixture
def converter_url():
    files = {
        "/muffin-converter": (ROOT / "src" / "muffin-converter.html").read_bytes(),
        "/assets/muffin-converter.js": (ASSETS / "muffin-converter.js").read_bytes(),
        "/assets/site.css": (ASSETS / "site.css").read_bytes(),
    }
    content_types = {
        "/muffin-converter": "text/html; charset=utf-8",
        "/assets/muffin-converter.js": "text/javascript; charset=utf-8",
        "/assets/site.css": "text/css; charset=utf-8",
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path not in files:
                self._reply(404, "text/plain", b"not found")
                return
            self._reply(200, content_types[self.path], files[self.path])

        def _reply(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _open(page: Page, base: str) -> None:
    # Abort third-party tags (GTM, Clarity) so the page loads only from the local server.
    page.route(lambda url: not url.startswith(base), lambda route: route.abort())
    page.goto(f"{base}/muffin-converter")


def _js_limits(page: Page) -> dict:
    return page.evaluate("() => window.MuffinConverter.LIMITS")


def _limit_for(page: Page, input_id: str) -> dict:
    return next(entry for entry in _js_limits(page).values() if entry["id"] == input_id)


def test_numeric_inputs_min_max_match_js_limits(page: Page, converter_url: str) -> None:
    _open(page, converter_url)
    for entry in _js_limits(page).values():
        low, high = entry["range"]
        field = page.locator(f"#{entry['id']}")
        min_max = (float(field.get_attribute("min")), float(field.get_attribute("max")))
        assert min_max == (low, high), entry["id"]


@pytest.mark.parametrize("input_id", INPUT_IDS)
def test_limit_boundaries_accept_inclusive_range_and_reject_outside(
    page: Page, converter_url: str, input_id: str
) -> None:
    _open(page, converter_url)
    entry = _limit_for(page, input_id)
    low, high = entry["range"]
    field = page.locator(f"#{input_id}")
    results = page.locator("#converter-results")
    error = page.locator("#converter-error")
    convert = page.get_by_role("button", name="Convert")

    for value in (low, high):
        field.fill(str(value))
        convert.click()
        expect(results).to_be_visible()
        expect(error).to_have_text("")
        expect(field).not_to_have_attribute("aria-invalid", "true")

    for value in (low - 1, high + 1):
        field.fill(str(value))
        convert.click()
        expect(error).to_have_text(f"{entry['label']} must be {low}–{high} {entry['unit']}.")
        expect(field).to_have_attribute("aria-invalid", "true")
        expect(results).to_be_hidden()


def test_default_submit_shows_results_and_focuses_heading(page: Page, converter_url: str) -> None:
    _open(page, converter_url)
    results = page.locator("#converter-results")
    expect(results).to_be_hidden()

    page.get_by_role("button", name="Convert").click()

    expect(results).to_be_visible()
    expect(page.locator("#results-heading")).to_be_focused()
    expect(page.locator("#loaf-cups")).to_have_text("4.4 cups")
    expect(page.locator("#standard-yield")).to_have_text("About 13 muffins")
    expect(page.locator("#standard-time")).to_have_text("18–24 min")
    expect(page.locator("#standard-check")).to_have_text("Start checking at 18 min")
    expect(page.locator("#mini-yield")).to_have_text("About 52 muffins")
    expect(page.locator("#mini-time")).to_have_text("12–18 min")
    expect(page.locator("#mini-check")).to_have_text("Start checking at 12 min")


def test_loaf_bake_time_over_limit_shows_error_and_hides_results(page: Page, converter_url: str) -> None:
    _open(page, converter_url)
    page.get_by_role("button", name="Convert").click()
    expect(page.locator("#converter-results")).to_be_visible()

    page.locator("#loaf-minutes").fill("121")
    page.get_by_role("button", name="Convert").click()

    expect(page.locator("#converter-error")).to_have_text("Loaf bake time must be 30–120 minutes.")
    expect(page.locator("#loaf-minutes")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#converter-results")).to_be_hidden()
