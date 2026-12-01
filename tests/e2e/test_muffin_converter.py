"""Browser tests for the muffin-pan portion planner."""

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
        "/favicon.svg": (ROOT / "src" / "favicon.svg").read_bytes(),
        "/assets/muffin-converter.js": (ASSETS / "muffin-converter.js").read_bytes(),
        "/assets/site.css": (ASSETS / "site.css").read_bytes(),
    }
    content_types = {
        "/muffin-converter": "text/html; charset=utf-8",
        "/favicon.svg": "image/svg+xml",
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
    page.route(lambda url: not url.startswith(base), lambda route: route.abort())
    page.goto(f"{base}/muffin-converter")


def _submit(page: Page) -> None:
    page.get_by_role("button", name="Plan portions").click()


def test_form_exposes_independent_family_pan_capacity_and_count_choices(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    expect(page.locator("#recipe-family option")).to_have_count(3)
    expect(page.locator("#pan-preset option")).to_have_count(6)
    expect(page.locator("#cavity-count-preset option")).to_have_count(6)
    expect(page.locator("#mixture-cups")).to_be_visible()
    expect(page.locator("#recipe-pan-fields")).to_be_hidden()
    expect(page.locator("#capacity-hint")).to_contain_text("vary by manufacturer")


def test_title_uses_requested_two_line_hierarchy(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)

    lines = page.locator(".converter-title__line")
    expect(lines).to_have_count(2)
    expect(lines.nth(0)).to_have_text("Recipe to Muffin Pan")
    expect(lines.nth(1)).to_have_text("Converter")


def test_converter_loads_shared_muffin_favicon(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)

    favicon = page.locator('link[rel="icon"]')
    expect(favicon).to_have_attribute("href", "/favicon.svg")
    expect(favicon).to_have_attribute("type", "image/svg+xml")
    favicon_response = page.request.get(f"{converter_url}/favicon.svg")
    assert favicon_response.ok
    assert favicon_response.headers["content-type"] == "image/svg+xml"


def test_default_measured_plan_reports_complete_portions_trays_and_remainder(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    _submit(page)

    expect(page.locator("#converter-results")).to_be_visible()
    expect(page.locator("#results-heading")).to_be_focused()
    expect(page.locator("#mixture-result")).to_have_text("Measured 4 cups")
    expect(page.locator("#complete-portions")).to_have_text("12")
    expect(page.locator("#full-trays")).to_have_text("1")
    expect(page.locator("#partial-tray")).to_have_text("None")
    expect(page.locator("#remainder")).to_have_text("0 cups")
    expect(page.locator("#portion-cups")).to_have_value("1/3")
    expect(page.locator("#portion-result")).to_have_text("⅓ cup")


def test_visible_fraction_is_the_value_used_for_batch_math(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#mixture-cups").fill("33.33")
    expect(page.locator("#portion-cups")).to_have_value("1/3")
    _submit(page)

    expect(page.locator("#complete-portions")).to_have_text("99")
    expect(page.locator("#remainder")).to_have_text("0.33 cup")
    expect(page.locator("#portion-result")).to_have_text("⅓ cup")


@pytest.mark.parametrize(
    ("entered_portion", "expected_portions", "expected_remainder"),
    [
        ("0.3333", "100", "0 cups"),
        ("0.3334", "99", "0.3234 cup"),
    ],
)
def test_nearby_decimals_remain_visible_as_decimals_and_keep_their_own_math(
    page: Page,
    converter_url: str,
    entered_portion: str,
    expected_portions: str,
    expected_remainder: str,
) -> None:
    _open(page, converter_url)
    page.locator("#mixture-cups").fill("33.33")
    page.locator("#portion-cups").fill(entered_portion)
    _submit(page)

    expect(page.locator("#complete-portions")).to_have_text(expected_portions)
    expect(page.locator("#remainder")).to_have_text(expected_remainder)
    expect(page.locator("#portion-result")).to_have_text(f"{entered_portion} cup")


def test_recipe_pan_mode_labels_capacity_times_fill_as_an_estimate(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#source-mode").select_option("recipePan")
    expect(page.locator("#recipe-pan-fields")).to_be_visible()
    expect(page.locator("#measured-source-fields")).to_be_hidden()
    _submit(page)

    expect(page.locator("#mixture-result")).to_have_text("Estimated 4 cups")
    expect(page.locator("#complete-portions")).to_have_text("12")
    expect(page.locator("#recipe-pan-fields")).to_contain_text(
        "nominal brim capacity × the fill fraction"
    )


def test_custom_measured_well_and_cavity_count_drive_partial_tray_math(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#pan-preset").select_option("custom")
    page.locator("#pan-capacity").fill("0.4")
    page.locator("#portion-cups").fill("0.3")
    page.locator("#cavity-count-preset").select_option("custom")
    page.locator("#cavity-count").fill("8")
    expect(page.locator("#portion-cups")).to_have_value("0.3")
    _submit(page)

    expect(page.locator("#complete-portions")).to_have_text("13")
    expect(page.locator("#full-trays")).to_have_text("1")
    expect(page.locator("#partial-tray")).to_have_text(
        "5 muffin cups in the final pan load"
    )
    expect(page.locator("#remainder")).to_have_text("0.1 cup")
    expect(page.locator("#capacity-result")).to_have_text(
        "0.4 cup nominal brim capacity"
    )


def test_custom_meat_pan_default_keeps_its_exact_decimal_capacity(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#recipe-family").select_option("meat")
    page.locator("#meat-type").select_option("noPoultry")
    page.locator("#pan-preset").select_option("custom")
    page.locator("#pan-capacity").fill("0.3333")

    expect(page.locator("#portion-cups")).to_have_value("0.3333")
    _submit(page)

    expect(page.locator("#converter-error")).to_have_text("")
    expect(page.locator("#converter-results")).to_be_visible()
    expect(page.locator("#portion-result")).to_have_text("0.3333 cup")


def test_custom_well_capacity_refreshes_the_family_default_portion(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#recipe-family").select_option("meat")
    page.locator("#pan-preset").select_option("custom")
    page.locator("#pan-capacity").fill("0.4")
    page.locator("#pan-capacity").press("Tab")

    expect(page.locator("#portion-cups")).to_have_value("0.4")


def test_meat_selector_changes_thermometer_endpoint(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#recipe-family").select_option("meat")
    expect(page.locator("#portion-cups")).to_have_value("0.5")
    expect(page.locator("#meat-fields")).to_be_visible()
    expect(page.locator("#quick-bread-fields")).to_be_hidden()
    _submit(page)
    expect(page.locator("#converter-error")).to_contain_text(
        "Choose whether the mixture contains poultry"
    )
    page.locator("#meat-type").select_option("poultryOnly")
    _submit(page)

    expect(page.locator("#first-check")).to_contain_text("25–35 minutes")
    expect(page.locator("#endpoint")).to_contain_text("165°F")

    page.locator("#meat-type").select_option("mixedPoultry")
    page.get_by_role("button", name="Plan portions").click()
    expect(page.locator("#endpoint")).to_contain_text("165°F")

    page.locator("#meat-type").select_option("noPoultry")
    page.get_by_role("button", name="Plan portions").click()
    expect(page.locator("#endpoint")).to_contain_text("160°F")
    expect(page.locator("#endpoint")).to_contain_text("food thermometer")
    expect(page.locator("#endpoint")).to_contain_text("Color is not")


def test_quick_bread_nonstandard_pan_does_not_extrapolate_time(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#pan-preset").select_option("mini")
    expect(page.locator("#cavity-count-preset")).to_have_value("24")
    expect(page.locator("#quick-bread-fields")).to_be_hidden()
    _submit(page)

    expect(page.locator("#full-trays")).to_have_text("2")
    expect(page.locator("#partial-tray")).to_have_text(
        "3 muffin cups in the final pan load"
    )
    expect(page.locator("#first-check")).to_contain_text("Baking is required")
    expect(page.locator("#first-check")).to_contain_text(
        "reviewed schedules support standard muffin cups only"
    )
    expect(page.locator("#endpoint")).to_contain_text("few moist crumbs")
    expect(page.locator("#guidance-caveat")).to_contain_text(
        "leavening, sugar, fat, or egg"
    )


def test_explicit_pan_count_survives_muffin_cup_size_change(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#cavity-count-preset").select_option("48")
    page.locator("#pan-preset").select_option("mini")

    expect(page.locator("#cavity-count-preset")).to_have_value("48")


def test_mini_default_survives_a_defaultless_custom_pan_detour(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#pan-preset").select_option("custom")
    expect(page.locator("#cavity-count-preset")).to_have_value("12")
    page.locator("#pan-preset").select_option("mini")

    expect(page.locator("#cavity-count-preset")).to_have_value("24")


def test_generic_mixture_has_no_invented_cooking_time(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#recipe-family").select_option("generic")
    _submit(page)

    expect(page.locator("#first-check")).to_contain_text(
        "No cooking time is estimated"
    )
    expect(page.locator("#guidance-caveat")).to_contain_text(
        "does not subtract an invented crust volume"
    )


def test_portion_cannot_exceed_measured_well_capacity(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#portion-cups").fill("0.6")
    _submit(page)

    expect(page.locator("#converter-error")).to_have_text(
        "Amount in each muffin cup must be at least 0.001 cup and no more than the cup’s brim capacity."
    )
    expect(page.locator("#portion-cups")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#converter-results")).to_be_hidden()


def test_subminimum_measured_mixture_fails_in_calculation_layer(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#mixture-cups").fill("0.0001")
    _submit(page)

    expect(page.locator("#converter-error")).to_contain_text("at least 0.001")
    expect(page.locator("#mixture-cups")).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#converter-results")).to_be_hidden()


def test_subminimum_custom_source_pan_fails_in_calculation_layer(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    page.locator("#source-mode").select_option("recipePan")
    page.locator("#source-pan").select_option("custom")
    page.locator("#source-pan-capacity").fill("0.0001")
    _submit(page)

    expect(page.locator("#converter-error")).to_contain_text("at least 0.001")
    expect(page.locator("#source-pan-capacity")).to_have_attribute(
        "aria-invalid", "true"
    )
    expect(page.locator("#converter-results")).to_be_hidden()


def test_results_preserve_source_links_and_capacity_disclosure(
    page: Page, converter_url: str
) -> None:
    _open(page, converter_url)
    _submit(page)
    results = page.locator("#converter-results")

    expect(results).to_contain_text("marketing labels")
    expect(results.locator('a[href*="kingarthurbaking.com"]')).to_have_count(1)
    expect(results.locator('a[href*="nordicware.com"]')).to_have_count(1)
    expect(results.locator('a[href*="wilton.com"]')).to_have_count(1)
    expect(results.locator('a[href*="bakingresources.com"]')).to_have_count(1)
    expect(results.locator('a[href*="foodsafety.gov"]')).to_have_count(1)
