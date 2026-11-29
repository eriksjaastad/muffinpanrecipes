"""Browser tests for /muffin-converter: quick-bread planning behavior.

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


def test_form_uses_batter_volume_and_supported_schedule(page: Page, converter_url: str) -> None:
    _open(page, converter_url)
    expect(page.locator("#batter-cups")).to_have_attribute("min", "0.34")
    expect(page.locator("#oven-temperature option")).to_have_count(3)
    expect(page.locator("body")).not_to_contain_text("Loaf pan inside size")
    expect(page.locator("body")).not_to_contain_text("mini")


def test_default_submit_shows_approximate_plan_and_focuses_heading(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    results = page.locator("#converter-results")
    expect(results).to_be_hidden()

    page.get_by_role("button", name="Plan my muffins").click()

    expect(results).to_be_visible()
    expect(page.locator("#results-heading")).to_be_focused()
    expect(page.locator("#batter-cups-result")).to_have_text("4 cups")
    expect(page.locator("#standard-yield")).to_have_text("About 12 standard muffins")
    expect(page.locator("#standard-batter")).to_have_text("about 1/3 cup per well")
    expect(page.locator("#standard-time")).to_have_text("about 30 minutes")
    expect(page.locator("#standard-check")).to_have_text("Start checking at 30 min")
    expect(page.locator("#oven-main")).to_have_text("Bake at 350°F")


@pytest.mark.parametrize(
    ("oven", "time", "check"),
    [("375", "23–28 minutes", "23"), ("400", "20–25 minutes", "20")],
)
def test_supported_schedule_updates_bake_window(
    page: Page, converter_url: str, oven: str, time: str, check: str
) -> None:
    _open(page, converter_url)
    page.locator("#oven-temperature").select_option(oven)
    page.get_by_role("button", name="Plan my muffins").click()

    expect(page.locator("#standard-time")).to_have_text(time)
    expect(page.locator("#standard-check")).to_have_text(f"Start checking at {check} min")


def test_batter_volume_outside_range_shows_error_and_hides_results(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.get_by_role("button", name="Plan my muffins").click()
    expect(page.locator("#converter-results")).to_be_visible()

    page.locator("#batter-cups").fill("0")
    page.get_by_role("button", name="Plan my muffins").click()

    expect(page.locator("#converter-error")).to_have_text("Prepared batter must be greater than 0 cups.")
    expect(page.locator("#batter-cups")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#converter-results")).to_be_hidden()


def test_less_than_one_portion_is_rejected(page: Page, converter_url: str) -> None:
    _open(page, converter_url)
    page.locator("#batter-cups").fill("0.25")
    page.get_by_role("button", name="Plan my muffins").click()

    expect(page.locator("#converter-error")).to_have_text(
        "Prepared batter must be at least 1/3 cup to plan one standard muffin."
    )
    expect(page.locator("#converter-results")).to_be_hidden()


def test_results_include_authoritative_source_links_and_method_caveats(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.get_by_role("button", name="Plan my muffins").click()
    results = page.locator("#converter-results")

    expect(results).to_contain_text("three-quarters to nearly full")
    expect(results).to_contain_text("no wet batter")
    expect(results).to_contain_text("cavity")
    expect(results).to_contain_text("does not change the leavening, sugar, fat, or egg")
    expect(results).to_contain_text("dome, sink, dry out")
    expect(results.locator('a[href*="kingarthurbaking.com"]')).to_have_count(1)
    expect(results.locator('a[href*="nordicware.com"]')).to_have_count(1)
