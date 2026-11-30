"""
Playwright smoke tests for the Muffin Pan Recipes admin dashboard.

Covers every admin route (happy path + error/empty states) and verifies:
- Response is 200 (or expected status)
- No raw JSON on HTML pages
- No 'FUNCTION_INVOCATION_FAILED' text
- Page contains expected structural elements (header nav)
- Interactive UI elements respond correctly (lightbox, run button)

How to run: ``scripts/test_browser.sh``
"""

import re

import pytest
from playwright.sync_api import Page, expect


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _check_page_basics(page: Page, url: str) -> None:
    """Assert no obvious error signals on the current page."""
    content = page.content()
    assert "FUNCTION_INVOCATION_FAILED" not in content, (
        f"Vercel invocation failure found on {url}"
    )


def _is_html_page(page: Page, url: str) -> None:
    """Assert the page renders HTML (not raw JSON)."""
    content = page.content().strip()
    # Raw JSON pages start with '{' or '['
    assert not re.match(r"^\s*[{\[]", content), (
        f"Expected HTML but got raw JSON on {url}"
    )
    # Must have a <body> tag
    assert "<body" in content.lower(), f"No <body> tag found on {url}"


def _has_nav(page: Page) -> bool:
    """Return True if the page has an admin nav header."""
    return page.locator("header").count() > 0


# ---------------------------------------------------------------------------
# Happy-path page loads
# ---------------------------------------------------------------------------

class TestHappyPath:
    """Each admin route should load without errors."""

    def test_dashboard(self, page: Page, live_server_url: str) -> None:
        url = f"{live_server_url}/admin/"
        page.goto(url, wait_until="networkidle")
        _check_page_basics(page, url)
        _is_html_page(page, url)
        assert _has_nav(page), "Dashboard should have a nav header"

    def test_episodes_list(self, page: Page, live_server_url: str) -> None:
        url = f"{live_server_url}/admin/episodes"
        page.goto(url, wait_until="networkidle")
        _check_page_basics(page, url)
        _is_html_page(page, url)
        assert _has_nav(page), "Episodes page should have a nav header"
        expect(page.get_by_text("Deterministic Browser Fixture")).to_be_visible()

    def test_recipes_list_is_html(self, page: Page, live_server_url: str) -> None:
        """The recipes page must render HTML (not raw JSON)."""
        url = f"{live_server_url}/admin/recipes"
        page.goto(url, wait_until="networkidle")
        _check_page_basics(page, url)
        _is_html_page(page, url)
        assert _has_nav(page), "Recipes page should have a nav header"

    def test_historical_image_request_is_saved_without_replacing_live_hero(
        self, page: Page, live_server_url: str
    ) -> None:
        url = f"{live_server_url}/admin/recipes/e2e-browser-cups/images"
        response = page.goto(url, wait_until="networkidle")
        assert response is not None and response.status == 200
        expect(page.get_by_text("Current live hero")).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Browser Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-browser-fixture.svg"
        )
        page.locator("#revision-comments").fill(
            "Use a deep pan; every baked portion must sit inside its well."
        )
        page.locator("#request-revision").click()
        expect(page.get_by_text("requested", exact=True)).to_be_visible()
        expect(page.get_by_text("Use a deep pan; every baked portion must sit inside its well.")).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Browser Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-browser-fixture.svg"
        )

    def test_historical_image_candidate_can_be_approved_without_replacing_live_hero(
        self, page: Page, live_server_url: str
    ) -> None:
        page.goto(f"{live_server_url}/admin/recipes/e2e-approve-cups/images", wait_until="networkidle")
        expect(page.locator(".approve-candidate")).to_have_count(1)
        page.locator("#decision-comments").fill("The food is seated correctly.")
        page.locator(".approve-candidate").click()
        expect(page.get_by_text("approved", exact=True)).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Approve Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-browser-fixture.svg"
        )

    def test_historical_image_candidates_can_be_rejected_without_replacing_live_hero(
        self, page: Page, live_server_url: str
    ) -> None:
        page.goto(f"{live_server_url}/admin/recipes/e2e-reject-cups/images", wait_until="networkidle")
        page.locator("#decision-comments").fill("The pan geometry is still wrong.")
        page.locator("#reject-candidates").click()
        expect(page.get_by_text("rejected", exact=True)).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Reject Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-browser-fixture.svg"
        )

    def test_historical_image_rollback_can_be_queued_without_replacing_live_hero(
        self, page: Page, live_server_url: str
    ) -> None:
        page.goto(f"{live_server_url}/admin/recipes/e2e-rollback-cups/images", wait_until="networkidle")
        expect(page.locator("#rollback-revision")).to_be_visible()
        page.locator("#rollback-revision").click()
        expect(page.get_by_text("rolling_back", exact=True)).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Rollback Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-published-fixture.svg"
        )

    def test_historical_image_rollback_is_explicitly_retired_before_another_shoot(
        self, page: Page, live_server_url: str
    ) -> None:
        page.goto(f"{live_server_url}/admin/recipes/e2e-finalize-cups/images", wait_until="networkidle")
        expect(page.locator("#request-revision")).to_have_count(0)
        expect(page.locator("#finalize-revision")).to_be_visible()
        page.locator("#finalize-revision").click()
        expect(page.get_by_text("finalized", exact=True)).to_be_visible()
        expect(page.locator("#request-revision")).to_be_visible()
        expect(page.locator('img[alt="Current hero for E2E Finalize Cups"]')).to_have_attribute(
            "src", "/assets/images/e2e-published-fixture.svg"
        )

    def test_health_returns_json(self, page: Page, live_server_url: str) -> None:
        url = f"{live_server_url}/health"
        page.goto(url, wait_until="networkidle")
        content = page.content()
        assert "healthy" in content, "Health endpoint should return status: healthy"


# ---------------------------------------------------------------------------
# Empty / error states
# ---------------------------------------------------------------------------

class TestEmptyAndErrorStates:
    """Admin pages should render styled HTML even when data is missing."""

    def test_nonexistent_episode_shows_error_page(
        self, page: Page, live_server_url: str
    ) -> None:
        url = f"{live_server_url}/admin/episodes/nonexistent-id"
        page.goto(url, wait_until="networkidle")
        _check_page_basics(page, url)
        _is_html_page(page, url)
        # Should show an error state (either in main content or in error template)
        content = page.content().lower()
        assert (
            "not found" in content
            or "error" in content
            or "no episode" in content
        ), "Nonexistent episode should show error/not-found message"

    def test_nonexistent_recipe_view_shows_error(
        self, page: Page, live_server_url: str
    ) -> None:
        url = f"{live_server_url}/admin/recipes/nonexistent/view"
        response = page.goto(url, wait_until="networkidle")
        assert response is not None and response.status == 404
        _check_page_basics(page, url)
        _is_html_page(page, url)
        expect(page.get_by_role("alert")).to_contain_text("not found")
        expect(page.get_by_role("button", name="Approve")).to_have_count(0)

    def test_unknown_admin_route_shows_404_page(
        self, page: Page, live_server_url: str
    ) -> None:
        """Unknown /admin/* paths should render the styled 404 page."""
        url = f"{live_server_url}/admin/nonexistent"
        page.goto(url, wait_until="networkidle")
        _check_page_basics(page, url)
        _is_html_page(page, url)
        assert _has_nav(page), "404 page should have nav header"
        content = page.content().lower()
        assert (
            "not found" in content or "404" in content
        ), "Unknown route should render styled 404"
        # Must NOT be raw FastAPI JSON error
        assert '"detail"' not in page.content(), (
            "Should not return raw FastAPI JSON 404"
        )


# ---------------------------------------------------------------------------
# Interactive tests (episode detail page)
# ---------------------------------------------------------------------------

class TestInteractiveElements:
    """Click through interactive UI elements on episode detail."""

    @pytest.fixture(autouse=True)
    def _navigate_to_first_episode(
        self, page: Page, live_server_url: str
    ) -> None:
        """Open the deterministic local fixture episode."""
        response = page.goto(
            f"{live_server_url}/admin/episodes/2026-W01", wait_until="networkidle"
        )
        assert response is not None and response.status == 200

    def test_run_compressed_week_button_is_clickable(
        self, page: Page, live_server_url: str
    ) -> None:
        """The 'Run Compressed Week' button should be present and enabled."""
        btn = page.locator("button", has_text=re.compile("run.*week", re.IGNORECASE))
        expect(btn).to_have_count(1)
        expect(btn).to_be_enabled()

    def test_image_lightbox_opens_on_thumbnail_click(
        self, page: Page, live_server_url: str
    ) -> None:
        """Clicking an image thumbnail should open the lightbox overlay."""
        thumbnail = page.locator("[data-lightbox-src], img[onclick], img.cursor-pointer").first
        expect(thumbnail).to_be_visible()
        thumbnail.click()
        lightbox = page.locator("#lightbox, [id*='lightbox'], .lightbox-overlay").first
        expect(lightbox).to_be_visible(timeout=2000)

    def test_lightbox_closes_on_overlay_click(
        self, page: Page, live_server_url: str
    ) -> None:
        """Clicking the lightbox overlay should close it."""
        thumbnail = page.locator("[data-lightbox-src], img[onclick], img.cursor-pointer").first
        expect(thumbnail).to_be_visible()
        thumbnail.click()
        lightbox = page.locator("#lightbox, [id*='lightbox'], .lightbox-overlay").first
        expect(lightbox).to_be_visible(timeout=2000)
        # Click the overlay itself (not the inner image)
        lightbox.click()
        expect(lightbox).to_be_hidden(timeout=2000)
