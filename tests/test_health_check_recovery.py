"""health_check.py recovery notification — ping 'all clear' only on FAIL->PASS.

A failing run alerts every configured channel; a healthy run should stay silent UNLESS the
previous run was failing, in which case it announces recovery. This is the
fix for a stale failure alert lingering for days with no 'working again'
counterpart (W24, 2026-06-10).
"""
from __future__ import annotations

import importlib
import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import requests

hc = importlib.import_module("scripts.health_check")

# The production CSP as Vercel serves it, so a passing check also proves the
# health check accepts the policy vercel.json actually ships.
_VERCEL_CSP = next(
    route["headers"]["Content-Security-Policy"]
    for route in json.loads((Path(__file__).parents[1] / "vercel.json").read_text())["routes"]
    if "Content-Security-Policy" in route.get("headers", {})
)


def _valid_headers():
    return {
        "x-frame-options": "DENY",
        "x-content-type-options": "nosniff",
        "referrer-policy": "strict-origin-when-cross-origin",
        "content-security-policy": _VERCEL_CSP,
    }


def _run(monkeypatch, tmp_path, *, healthy: bool):
    """Run main() with the 3 network checks stubbed to pass/fail, capturing
    Discord posts. Returns the list of posted message strings."""
    monkeypatch.setenv("MUFFINPAN_HEALTH_STATE_FILE", str(tmp_path / "status"))
    monkeypatch.setenv("MUFFINPAN_DISCORD_WEBHOOK", "https://discord.test/webhook")

    def _catalog(report, baseline, *, base_url):
        report.passed.append("catalog_counts_match_baseline") if healthy \
            else report.failed.append(("catalog_counts_match_baseline", "drift"))

    def _teaser(report, *, base_url):
        report.passed.append("teaser_is_current_iso_week")

    def _this_week(report, *, base_url):
        report.passed.append("this_week_renders") if healthy \
            else report.failed.append(("this_week_renders", "thin page"))

    def _pass(report, *, base_url):
        report.passed.append("stubbed")

    def _episode(report, *, base_url, expect_episode=None):
        report.passed.append("episode_integrity")

    def _alert_channel(report):
        # Stubbed like every other check here. conftest strips RESEND_API_KEY
        # and ALERT_EMAIL_TO from every test, so the real check (#7153) would
        # fail on principle in a suite that is about WHICH runs announce
        # themselves, not about the channel.
        report.passed.append("alert_channel_can_send")

    posts: list[str] = []
    with patch.object(hc, "check_alert_channel", _alert_channel), \
         patch.object(hc, "check_catalog_counts_match", _catalog), \
         patch.object(hc, "check_teaser_current_week", _teaser), \
         patch.object(hc, "check_this_week_page", _this_week), \
         patch.object(hc, "check_episode_integrity", _episode), \
         patch.object(hc, "check_recipe_page_images", _pass), \
         patch.object(hc, "check_sitemap_pages", _pass), \
         patch.object(hc, "check_static_security_headers", _pass), \
         patch.object(hc, "check_unmatched_url_404", _pass), \
         patch.object(hc, "check_character_bios", _pass), \
         patch.object(hc.sys, "argv", ["health_check.py", "--monitor"]):
        # Capture at the alert seam, not the transport. health_check no longer
        # owns a webhook — it formats and hands off to
        # backend/utils/alerts.py::send_alert, which fans out to every
        # configured channel. These tests are about WHICH runs announce
        # themselves, so the dispatcher is the right place to intercept.
        with patch.object(hc, "send_alert") as send:
            send.side_effect = lambda subject, body, severity="warning", **kw: (
                posts.append(f"{subject}\n{body}") or True
            )
            rc = hc.main()
    return rc, posts


def test_failing_run_alerts_and_records_failed(monkeypatch, tmp_path):
    rc, posts = _run(monkeypatch, tmp_path, healthy=False)
    assert rc == 1
    assert len(posts) == 1
    assert posts[0] == "Health check failed\n2 of 10 checks failing"
    assert hc.read_last_status() == "failed"


def test_legacy_plain_failed_state_recovers_and_migrates_to_json(monkeypatch, tmp_path):
    state = tmp_path / "status"
    state.write_text("failed", encoding="utf-8")

    rc, posts = _run(monkeypatch, tmp_path, healthy=True)

    assert rc == 0
    assert posts == ["Health check recovered\n10 checks passing"]
    assert json.loads(state.read_text(encoding="utf-8")) == {
        "failures": [],
        "status": "passed",
    }


def test_makefile_exposes_explicit_production_monitor_command():
    makefile = (Path(__file__).parents[1] / "Makefile").read_text(encoding="utf-8")
    assert "health-monitor:" in makefile
    assert (
        "doppler run --project muffinpanrecipes --config prd -- "
        "uv run python scripts/health_check.py --monitor"
    ) in makefile


def test_recovery_ping_fires_after_a_failure(monkeypatch, tmp_path):
    # First a failure...
    _run(monkeypatch, tmp_path, healthy=False)
    # ...then a healthy run must announce recovery.
    rc, posts = _run(monkeypatch, tmp_path, healthy=True)
    assert rc == 0
    assert len(posts) == 1
    assert posts[0] == "Health check recovered\n10 checks passing"
    assert hc.read_last_status() == "passed"


def test_steady_healthy_runs_stay_silent(monkeypatch, tmp_path):
    _run(monkeypatch, tmp_path, healthy=True)         # first pass: no prior state
    rc, posts = _run(monkeypatch, tmp_path, healthy=True)  # second pass
    assert rc == 0
    assert posts == []  # no spam when already healthy


def test_first_ever_run_healthy_does_not_announce_recovery(monkeypatch, tmp_path):
    rc, posts = _run(monkeypatch, tmp_path, healthy=True)
    assert rc == 0
    assert posts == []  # no state file yet -> not a recovery


def test_alerts_are_status_only_and_the_cli_keeps_the_diagnostics(monkeypatch, tmp_path, capsys):
    """#7930: the alert is a status and a count; which check failed, and
    why, stays on the CLI output and in the log, never in the alert."""
    _, fail_posts = _run(monkeypatch, tmp_path, healthy=False)
    for detail in ("drift", "thin page", "catalog_counts_match_baseline", "this_week_renders"):
        assert detail not in fail_posts[0]
    assert "Failed: 2" in capsys.readouterr().out


def test_post_alert_keeps_its_severities():
    report = hc.Report(passed=["a"], failed=[("b", "x" * 5000)])
    with patch.object(hc, "send_alert") as send:
        hc.post_alert(report)
        hc.post_recovery(hc.Report(passed=["a", "b"]))
    assert send.call_args_list[0].kwargs == {
        "subject": "Health check failed", "body": "1 of 2 checks failing", "severity": "critical",
    }
    assert send.call_args_list[1].kwargs == {
        "subject": "Health check recovered", "body": "2 checks passing", "severity": "info",
    }


# ---------------------------------------------------------------------------
# this_week_renders must NOT false-alarm on the Monday pre-cron placeholder
# (2026-06-22: two false alerts fired during the legitimate pre-cron window).
# ---------------------------------------------------------------------------

def _http_error(status_code: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"{status_code} from blob", response=response)


def _episode_page(lines: int) -> str:
    """A real /this-week page: Monday complete with `lines` dialogue lines,
    rendered by the production renderer."""
    from backend.publishing.episode_renderer import render_episode_page

    cast = ["Margaret Chen", "Julian Torres", "Marcus Reid"]
    return render_episode_page(
        {
            "episode_id": "2026-W41",
            "concept": "Black Sesame Popovers",
            "stages": {"monday": {
                "status": "complete",
                "recipe_data": {"title": "Black Sesame Popover Cups"},
                "dialogue": [
                    {"day": "monday", "character": cast[i % 3], "message": f"Line {i}."}
                    for i in range(lines)
                ],
            }},
        },
        catalog=[],
    )


def _placeholder() -> str:
    from backend.admin.episode_routes import _placeholder_page

    return _placeholder_page("2026-W41", in_progress=True)


def _run_this_week(*, body: str, episode, fetch_error: Exception | None = None):
    """Run check_this_week_page with /this-week serving `body` and the
    current-week episode JSON stubbed (episode=None simulates a 404;
    fetch_error, when given, is raised by the episode read instead)."""
    def _fake_json(url, timeout=15):
        if fetch_error is not None:
            raise fetch_error
        if episode is None:
            raise _http_error(404)
        return episode

    report = hc.Report()
    with patch.object(hc, "_fetch_text", lambda url, timeout=15: (200, body)), \
         patch.object(hc, "_fetch_json", _fake_json):
        hc.check_this_week_page(report)
    return report


def test_this_week_full_page_passes():
    r = _run_this_week(body=_episode_page(10), episode=None)
    assert "this_week_renders" in r.passed and not r.failed


def test_this_week_thin_before_monday_cron_passes():
    # New ISO week, episode not generated yet (404) -> placeholder is expected.
    r = _run_this_week(body=_placeholder(), episode=None)
    assert "this_week_renders" in r.passed and not r.failed


def test_this_week_thin_with_monday_incomplete_passes():
    # Episode exists but Monday not complete yet -> still the pre-cron window.
    ep = {"stages": {"monday": {"status": None}}}
    r = _run_this_week(body=_placeholder(), episode=ep)
    assert "this_week_renders" in r.passed and not r.failed


def test_this_week_thin_when_monday_complete_fails():
    # Monday IS complete but the page is thin -> a REAL render failure.
    ep = {"stages": {"monday": {"status": "complete"}}}
    r = _run_this_week(body=_placeholder(), episode=ep)
    assert r.failed and r.failed[0][0] == "this_week_renders"


def test_this_week_short_real_page_passes():
    # W41 (2026-10-05): a correct 7-line Monday page was 18,928 bytes, and the
    # old 20,000-byte floor failed it as a render failure. Length is not health.
    body = _episode_page(6)
    assert hc.EPISODE_PAGE_MARKER in body
    ep = {"stages": {"monday": {"status": "complete"}}}
    r = _run_this_week(body=body, episode=ep)
    assert "this_week_renders" in r.passed and not r.failed


def test_this_week_large_page_without_conversation_when_due_fails():
    # Size never vouches for a page: a big body with no rendered dialogue is
    # not an episode page once a stage has completed.
    ep = {"stages": {"monday": {"status": "complete"}}}
    r = _run_this_week(body=_placeholder() + "<!--" + "x" * 30_000 + "-->", episode=ep)
    assert r.failed and r.failed[0][0] == "this_week_renders"
    assert "no rendered conversation" in r.failed[0][1]


def test_placeholder_never_carries_the_episode_marker():
    for in_progress in (True, False):
        from backend.admin.episode_routes import _placeholder_page

        assert hc.EPISODE_PAGE_MARKER not in _placeholder_page("2026-W41", in_progress)


# #7833: a Blob read failure is not "no episode yet". Passing it as the
# expected placeholder hid exactly the render failures this check exists for.

def test_this_week_thin_with_blob_5xx_fails():
    r = _run_this_week(body=_placeholder(), episode=None, fetch_error=_http_error(503))
    assert not r.passed
    assert r.failed and r.failed[0][0] == "this_week_renders"
    assert "could not be read from blob" in r.failed[0][1]


def test_this_week_thin_with_blob_timeout_fails():
    r = _run_this_week(
        body=_placeholder(), episode=None, fetch_error=requests.Timeout("read timed out")
    )
    assert r.failed and r.failed[0][0] == "this_week_renders"
    assert "Timeout" in r.failed[0][1]


def test_this_week_thin_with_unparseable_episode_fails():
    r = _run_this_week(
        body=_placeholder(), episode=None, fetch_error=ValueError("Expecting value")
    )
    assert r.failed and r.failed[0][0] == "this_week_renders"


def test_this_week_full_page_ignores_blob_failure():
    # A full page never consults the episode, so a blob outage cannot fail it.
    r = _run_this_week(body=_episode_page(10), episode=None, fetch_error=_http_error(503))
    assert "this_week_renders" in r.passed and not r.failed


# ---------------------------------------------------------------------------
# check_recipe_page_images must catch a broken HERO image on the RENDERED page
# even when the catalog image is fine (the W10 lemon-meringue 404, 2026-06-29).
# ---------------------------------------------------------------------------

_HERO = '<img src="/blob-images/abc/round_1/macro_closeup.png" alt="x">'


def _run_recipe_images(*, recipes, body="", page_status=200, head_status=200):
    """Run check_recipe_page_images with the catalog, recipe page, and image
    HEAD all stubbed. head_status applies to every HEADed image."""
    class _Resp:
        def __init__(self, code):
            self.status_code = code

    report = hc.Report()
    with patch.object(hc, "_fetch_json", lambda url, timeout=15: {"recipes": recipes}), \
         patch.object(hc, "_fetch_text", lambda url, timeout=15: (page_status, body)), \
         patch.object(hc, "requests") as req:
        req.head.return_value = _Resp(head_status)
        hc.check_recipe_page_images(report)
    return report


def test_recipe_images_all_ok_passes():
    r = _run_recipe_images(recipes=[{"slug": "good-cups"}], body=_HERO, head_status=200)
    assert "recipe_page_hero_images_load" in r.passed and not r.failed


def test_recipe_images_404_hero_fails_and_names_recipe():
    r = _run_recipe_images(
        recipes=[{"slug": "mini-lemon-meringue-cups"}], body=_HERO, head_status=404
    )
    assert r.failed and r.failed[0][0] == "recipe_page_hero_images_load"
    assert "mini-lemon-meringue-cups" in r.failed[0][1]


def test_recipe_images_page_itself_404_is_flagged():
    r = _run_recipe_images(recipes=[{"slug": "gone"}], body="", page_status=404)
    assert r.failed and "gone" in r.failed[0][1]


def test_recipe_images_placeholder_with_no_image_passes():
    # A page with no real image asset (e.g. "Photo coming Wednesday") has
    # nothing to HEAD -> it must NOT fail, even if HEADs would 500.
    r = _run_recipe_images(
        recipes=[{"slug": "pending"}], body="<div>Photo coming Wednesday</div>", head_status=500
    )
    assert "recipe_page_hero_images_load" in r.passed and not r.failed


class _Response:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _public_html(path: str, *, recipe: bool = False, duplicate_ga4: bool = False) -> str:
    base = "https://preview.example"
    ga4 = f"""
      <script async src="https://www.googletagmanager.com/gtag/js?id={hc.GA4_MEASUREMENT_ID}"></script>
      <script>gtag('config', '{hc.GA4_MEASUREMENT_ID}');</script>
    """
    if duplicate_ga4:
        ga4 += ga4
    recipe_json = ""
    hero = ""
    if recipe:
        recipe_json = """
        <script type="application/ld+json">{
          "@context": "https://schema.org",
          "@type": "Recipe",
          "name": "Apple Cups",
          "image": ["https://preview.example/blob-images/apple.jpg"],
          "recipeIngredient": ["1 apple"],
          "recipeInstructions": [{"@type": "HowToStep", "text": "Bake."}]
        }</script>
        """
        hero = '<img src="/blob-images/apple.jpg" width="1024" height="768" alt="Apple Cups">'
    return f"""
    <html><head>{ga4}
      <link rel="canonical" href="{base}{path}">
      <meta property="og:url" content="{base}{path}">
      {recipe_json}
    </head><body>{hero}</body></html>
    """


def test_sitemap_pages_rebases_absolute_locations_and_prints_each_url(capsys):
    base = "https://preview.example"
    sitemap = """<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://muffinpanrecipes.com/</loc></url>
      <url><loc>https://muffinpanrecipes.com/recipes</loc></url>
      <url><loc>https://muffinpanrecipes.com/recipes/apple-cups</loc></url>
    </urlset>
    """
    pages = {
        f"{base}/": _public_html("/"),
        f"{base}/recipes": _public_html("/recipes"),
        f"{base}/recipes/apple-cups": _public_html("/recipes/apple-cups", recipe=True),
    }
    requested = []

    def get(url, timeout):
        requested.append(url)
        if url == f"{base}/sitemap.xml":
            return _Response(text=sitemap)
        return _Response(text=pages[url], headers=_valid_headers())

    report = hc.Report()
    with patch.object(hc.requests, "get", side_effect=get), patch.object(
        hc.requests, "head", return_value=_Response()
    ):
        hc.check_sitemap_pages(report, base)

    assert report.ok
    assert requested == [
        f"{base}/sitemap.xml",
        f"{base}/",
        f"{base}/recipes",
        f"{base}/recipes/apple-cups",
    ]
    output = capsys.readouterr().out
    assert "PASS /recipes/apple-cups" in output
    assert "muffinpanrecipes.com/recipes/apple-cups" not in output


def test_sitemap_page_failure_reports_url_and_exact_ga4_failure(capsys):
    base = "https://preview.example"
    sitemap = '<urlset><url><loc>https://preview.example/recipes/bad</loc></url></urlset>'
    page = _public_html("/recipes/bad", recipe=True, duplicate_ga4=True)
    report = hc.Report()
    with patch.object(
        hc, "_fetch_text", return_value=(200, sitemap)
    ), patch.object(
        hc, "_fetch_page",
        return_value=(200, page, _valid_headers()),
    ), patch.object(hc.requests, "head", return_value=_Response()):
        hc.check_sitemap_pages(report, base)

    assert report.failed and report.failed[0][0] == "sitemap_pages"
    assert "/recipes/bad" in report.failed[0][1]
    assert "GA4 loader occurs 2 times" in report.failed[0][1]
    assert "FAIL /recipes/bad" in capsys.readouterr().out


def test_preview_main_failure_has_no_alert_or_status_side_effects(monkeypatch):
    monkeypatch.setenv("MUFFINPAN_DISCORD_WEBHOOK", "https://discord.test/webhook")

    def _fail(report, *args, **kwargs):
        report.failed.append(("preview_check", "expected failure"))

    with patch.object(hc, "check_catalog_counts_match", _fail), \
         patch.object(hc, "check_teaser_current_week", _fail), \
         patch.object(hc, "check_this_week_page", _fail), \
         patch.object(hc, "check_recipe_page_images", _fail), \
         patch.object(hc, "check_sitemap_pages", _fail), \
         patch.object(hc, "check_static_security_headers", _fail), \
         patch.object(hc, "check_unmatched_url_404", _fail), \
         patch.object(hc, "check_episode_integrity", _fail), \
         patch.object(hc, "check_character_bios", _fail), \
         patch.object(hc, "post_alert") as alert, \
         patch.object(hc, "post_recovery") as recovery, \
         patch.object(hc, "write_status") as write_status, \
         patch.object(hc.sys, "argv", [
             "health_check.py", "--base-url", "https://preview.example"
         ]):
        rc = hc.main()

    assert rc == 1
    alert.assert_not_called()
    recovery.assert_not_called()
    write_status.assert_not_called()


def _stub_main_checks(stack: ExitStack) -> None:
    """Keep CLI gating tests focused on alert-channel selection."""
    for name in (
        "check_catalog_counts_match",
        "check_teaser_current_week",
        "check_this_week_page",
        "check_episode_integrity",
        "check_recipe_page_images",
        "check_sitemap_pages",
        "check_static_security_headers",
        "check_unmatched_url_404",
        "check_character_bios",
    ):
        stack.enter_context(patch.object(hc, name, lambda *args, **kwargs: None))


def test_preview_main_skips_alert_channel_configuration_check(monkeypatch):
    with ExitStack() as stack:
        _stub_main_checks(stack)
        alert_channel = stack.enter_context(
            patch.object(hc, "check_alert_channel", side_effect=AssertionError("must skip"))
        )
        stack.enter_context(patch.object(hc.sys, "argv", ["health_check.py", "--base-url", "https://preview.example"]))
        assert hc.main() == 0
        alert_channel.assert_not_called()


def test_preview_refuses_monitor_mode_before_checks_run(capsys):
    with patch.object(hc.sys, "argv", [
        "health_check.py", "--base-url", "https://preview.example", "--monitor"
    ]):
        try:
            hc.main()
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError("preview monitor mode must fail closed")
    assert "--monitor is allowed only for the production base URL" in capsys.readouterr().err


def test_default_and_no_alert_are_read_only_but_monitor_requires_channel(monkeypatch):
    with ExitStack() as stack:
        _stub_main_checks(stack)
        alert_channel = stack.enter_context(patch.object(hc, "check_alert_channel"))
        write_status = stack.enter_context(patch.object(hc, "write_status"))
        stack.enter_context(patch.object(hc.sys, "argv", ["health_check.py", "--no-alert"]))
        assert hc.main() == 0
        alert_channel.assert_not_called()
        write_status.assert_not_called()

    with ExitStack() as stack:
        _stub_main_checks(stack)
        alert_channel = stack.enter_context(patch.object(hc, "check_alert_channel"))
        write_status = stack.enter_context(patch.object(hc, "write_status"))
        stack.enter_context(patch.object(hc.sys, "argv", ["health_check.py"]))
        assert hc.main() == 0
        alert_channel.assert_not_called()
        write_status.assert_not_called()

    with ExitStack() as stack:
        _stub_main_checks(stack)
        alert_channel = stack.enter_context(patch.object(hc, "check_alert_channel"))
        stack.enter_context(patch.object(hc, "post_alert"))
        stack.enter_context(patch.object(hc, "write_status"))
        stack.enter_context(patch.object(hc.sys, "argv", ["health_check.py", "--monitor"]))
        assert hc.main() == 0
        alert_channel.assert_called_once()



def test_failed_monitor_state_keeps_bounded_secret_free_probe_receipt(monkeypatch, tmp_path):
    state = tmp_path / "health-status.json"
    synthetic_secret = "must-not-survive-in-state"
    monkeypatch.setenv("MUFFINPAN_HEALTH_STATE_FILE", str(state))
    report = hc.Report(
        failed=[
            (
                "alert_channel_can_send",
                f'{{"access_token":"{synthetic_secret}"}} Authorization: Bearer {synthetic_secret}',
            )
        ]
    )

    hc.write_status("failed", report)

    payload = json.loads(state.read_text(encoding="utf-8"))
    assert payload == {
        "failures": [
            {
                "check": "alert_channel_can_send",
                "reason": "alert channel is not configured for this process",
            }
        ],
        "status": "failed",
    }
    assert synthetic_secret not in state.read_text(encoding="utf-8")
    assert hc.read_last_status() == "failed"


def test_unknown_probe_uses_fixed_safe_reason_without_raw_detail(monkeypatch, tmp_path):
    state = tmp_path / "health-status.json"
    monkeypatch.setenv("MUFFINPAN_HEALTH_STATE_FILE", str(state))
    hc.write_status("failed", hc.Report(failed=[("new_probe", "private raw detail")]))

    receipt = json.loads(state.read_text(encoding="utf-8"))["failures"][0]
    assert receipt == {
        "check": "new_probe",
        "reason": "health check failed; inspect the bounded run log",
    }
    assert "private raw detail" not in state.read_text(encoding="utf-8")


def test_static_headers_and_unmatched_url_are_checked():
    base = "https://preview.example"
    headers = _valid_headers()
    responses = {
        f"{base}/": _Response(headers=headers),
        f"{base}{hc.UNMATCHED_PATH}": _Response(status_code=404, headers=headers),
        f"{base}/health": _Response(headers=headers),
    }
    with patch.object(hc, "_fetch_page", side_effect=lambda url: (
        responses[url].status_code, responses[url].text, responses[url].headers
    )):
        report = hc.Report()
        hc.check_static_security_headers(report, base)
        hc.check_unmatched_url_404(report, base)
    assert report.ok


def test_recipe_json_ld_and_dimensions_reject_bad_markup():
    valid = _public_html("/recipes/apple-cups", recipe=True)
    hc._check_recipe_json_ld(valid)
    hc._check_intrinsic_image_dimensions(valid)

    try:
        hc._check_intrinsic_image_dimensions(valid.replace('height="768"', ""))
    except AssertionError as exc:
        assert "height" in str(exc)
    else:
        raise AssertionError("missing intrinsic height was not rejected")


def test_csp_must_allow_google_tag_in_script_sources():
    hc._check_csp({"content-security-policy": _valid_headers()["content-security-policy"]})
    try:
        hc._check_csp({
            "content-security-policy": "default-src 'self'; connect-src https://www.googletagmanager.com"
        })
    except AssertionError as exc:
        assert "required directives" in str(exc)
    else:
        raise AssertionError("CSP allowing GTM only in connect-src was accepted")


def _assert_csp_rejected(csp: str, expected_detail: str) -> None:
    try:
        hc._check_csp({"content-security-policy": csp})
    except AssertionError as exc:
        assert expected_detail in str(exc)
    else:
        raise AssertionError("CSP with an unauthorized policy entry was accepted")


def test_csp_rejects_extra_script_source():
    csp = _valid_headers()["content-security-policy"]
    _assert_csp_rejected(
        csp.replace(
            "https://www.googletagmanager.com",
            "https://www.googletagmanager.com https://evil.example",
        ),
        "script-src",
    )


def test_csp_rejects_extra_style_source():
    csp = _valid_headers()["content-security-policy"]
    _assert_csp_rejected(
        csp.replace(
            "style-src 'self' 'unsafe-inline'",
            "style-src 'self' 'unsafe-inline' https://evil.example",
        ),
        "style-src",
    )


def test_csp_rejects_reintroduced_font_hosts():
    # #6892 dropped the Google Fonts hosts; a policy that lets them back in
    # must fail the check so the drift is caught before promotion.
    csp = _valid_headers()["content-security-policy"]
    _assert_csp_rejected(
        csp.replace("font-src 'self'", "font-src 'self' https://fonts.gstatic.com"),
        "font-src",
    )


def test_csp_rejects_extra_connect_source():
    csp = _valid_headers()["content-security-policy"]
    _assert_csp_rejected(
        csp.replace(
            "https://*.googletagmanager.com",
            "https://*.googletagmanager.com https://evil.example",
        ),
        "connect-src",
    )


def test_csp_rejects_extra_directive():
    csp = _valid_headers()["content-security-policy"] + "; media-src 'self'"
    _assert_csp_rejected(csp, "media-src")


def test_preview_catalog_check_does_not_fetch_production_catalog():
    base = "https://preview.example"
    requested = []

    def fetch(url, timeout=15):
        requested.append(url)
        return {"recipes": [{"slug": "preview-cup"}]}

    report = hc.Report()
    with patch.object(hc, "_fetch_json", fetch):
        hc.check_catalog_counts_match(report, baseline=1, base_url=base)

    assert report.ok
    assert requested == [f"{base}/recipes.json"]
    assert hc.CATALOG_BLOB_URL not in requested


def test_static_security_headers_reject_wrong_value():
    base = "https://preview.example"
    headers = _valid_headers()
    headers["x-frame-options"] = "SAMEORIGIN"
    responses = {
        f"{base}/": _Response(headers=headers),
        f"{base}{hc.UNMATCHED_PATH}": _Response(status_code=404, headers=headers),
        f"{base}/health": _Response(headers=headers),
    }
    with patch.object(hc, "_fetch_page", side_effect=lambda url: (
        responses[url].status_code, responses[url].text, responses[url].headers
    )):
        report = hc.Report()
        hc.check_static_security_headers(report, base)
    assert report.failed
    assert "expected 'DENY'" in report.failed[0][1]


def test_static_security_headers_check_lambda_health_route():
    base = "https://preview.example"
    headers = _valid_headers()
    responses = {
        f"{base}/": _Response(headers=headers),
        f"{base}{hc.UNMATCHED_PATH}": _Response(status_code=404, headers=headers),
        f"{base}/health": _Response(headers={}),
    }
    with patch.object(hc, "_fetch_page", side_effect=lambda url: (
        responses[url].status_code, responses[url].text, responses[url].headers
    )):
        report = hc.Report()
        hc.check_static_security_headers(report, base)

    assert report.failed
    assert "/health" in report.failed[0][1]


def _http_error(status_code: int):
    import requests

    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(f"HTTP {status_code}", response=response)


def test_episode_integrity_treats_only_404_as_pre_monday_window():
    def fetch(url, timeout=15):
        raise _http_error(404)

    report = hc.Report()
    with patch.object(hc, "_fetch_json", fetch):
        hc.check_episode_integrity(report)
    assert report.ok


def test_episode_integrity_fails_on_blob_read_error_instead_of_passing():
    """A 5xx or network failure is a failed read, not 'no episode yet' (#7587)."""
    import requests

    for exc in (_http_error(503), requests.ConnectionError("blob unreachable")):
        def fetch(url, timeout=15, _exc=exc):
            raise _exc

        report = hc.Report()
        with patch.object(hc, "_fetch_json", fetch):
            hc.check_episode_integrity(report)
        assert not report.ok, f"{type(exc).__name__} must fail the check"
        assert "could not be read from blob" in report.failed[0][1]
