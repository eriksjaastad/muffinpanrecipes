"""Public-story pages: /about, /engineering, and the first field note.

Focused on what these pages must get right before anyone reads them: friendly
public copy, accurate technical claims, attribution to the human author,
cross-links, and no internal evidence ledger, private paths, or secrets.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from backend.publishing.analytics import GA4_MEASUREMENT_ID
from backend.publishing.static_renderer import render_sitemap

SRC = Path(__file__).resolve().parents[1] / "src"
ABOUT = SRC / "about.html"
INDEX = SRC / "engineering" / "index.html"
POST = SRC / "engineering" / "from-six-voices-to-one-author" / "index.html"
PAGES = {"index": INDEX, "post": POST}
POST_URL = "https://muffinpanrecipes.com/engineering/from-six-voices-to-one-author"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _json_ld(page: str) -> dict:
    start = page.index('application/ld+json">') + len('application/ld+json">')
    return json.loads(page[start : page.index("</script>", start)])


def test_engineering_pages_have_canonical_og_and_ga4() -> None:
    expected_canonical = {
        "index": "https://muffinpanrecipes.com/engineering",
        "post": POST_URL,
    }
    for key, path in PAGES.items():
        page = _read(path)
        assert f'<link rel="canonical" href="{expected_canonical[key]}">' in page, key
        assert f'<meta property="og:url" content="{expected_canonical[key]}">' in page, key
        assert 'name="twitter:card" content="summary_large_image"' in page, key
        assert f"googletagmanager.com/gtag/js?id={GA4_MEASUREMENT_ID}" in page, key
        assert page.count(f"gtag('config', '{GA4_MEASUREMENT_ID}')") == 1, key
        assert '<link rel="stylesheet" href="/assets/site.css">' in page, key


def test_engineering_pages_credit_erik_sjaastad() -> None:
    """Attribution: the human author is named in structured data, and the post
    carries a visible byline. Nothing is credited to a character or a model."""
    for key, path in PAGES.items():
        assert _json_ld(_read(path))["author"] == {"@type": "Person", "name": "Erik Sjaastad"}, key
    assert "By Erik Sjaastad" in _read(POST)
    assert "Erik Sjaastad" in _read(ABOUT)


def test_engineering_pages_cross_link_each_other_and_about() -> None:
    about = _read(ABOUT)
    index = _read(INDEX)
    post = _read(POST)
    assert 'href="/engineering"' in about
    assert 'href="/engineering/from-six-voices-to-one-author"' in index
    assert 'href="/about"' in index
    assert 'href="/engineering"' in post
    assert 'href="/about"' in post


def test_engineering_links_have_persistent_underline() -> None:
    """Links must be distinguishable without hover: the global `a` rule removes
    underlines, so each engineering link selector needs its own underline rule."""
    css = _read(SRC / "assets" / "site.css")
    rules = [
        ({sel.strip() for sel in selectors.split(",")}, body)
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    ]
    required = [
        ".engineering-index .engineering-list__title a",
        ".engineering-index .about-copy a",
        ".engineering-post .about-copy a",
    ]
    for selector in required:
        bodies = [body for sels, body in rules if selector in sels]
        assert any(re.search(r"text-decoration(-line)?:\s*underline", b) for b in bodies), selector
    assert 'class="site-main engineering-index"' in _read(INDEX)


REPO = SRC.parent
SOURCE_FILES = [
    "docs/PRD.md",
    "docs/CREATIVE_BIBLE.md",
    "backend/data/agent_personalities.json",
    "docs/conversation-lab/DIALS.md",
    "docs/conversation-lab/RESEARCH_PLAN.md",
    "DECISIONS.md",
    "RUNBOOK.md",
    "scripts/simulate_dialogue_week.py",
]
# Chronological: repository start (Jan 3), launch (Jan 4), character build
# (Jan 22), bakery sitcom (Feb 25); then the later dialogue commits.
ORIGIN_COMMITS = ["1b1d080", "10beea9", "0a5d74a", "dd97a4d"]
SOURCE_COMMITS = ORIGIN_COMMITS + ["5eb63f6", "bf44248", "c601773"]
def test_evidence_exists_but_internal_ledger_is_not_public_copy() -> None:
    """Repository evidence remains available to tests and reviewers, while
    readers get a story rather than file paths, commit hashes, and source logs."""
    for path in SOURCE_FILES:
        assert (REPO / path).is_file(), path
    is_shallow = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=REPO,
        capture_output=True,
        check=True,
        text=True,
        timeout=5,
    ).stdout.strip() == "true"
    if not is_shallow:
        queries = "".join(f"{commit}^{{commit}}\n" for commit in SOURCE_COMMITS)
        resolved = subprocess.run(
            ["git", "cat-file", "--batch-check"],
            cwd=REPO,
            input=queries,
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        ).stdout.splitlines()
        assert len(resolved) == len(SOURCE_COMMITS)
        for commit, line in zip(SOURCE_COMMITS, resolved, strict=True):
            fields = line.split()
            assert len(fields) == 3 and fields[1] == "commit", (commit, line)
    for path in (ABOUT, INDEX, POST):
        page = _read(path)
        assert 'class="about-copy source-note"' not in page, path.name
        assert "Sources:" not in page, path.name
        for source in SOURCE_FILES + SOURCE_COMMITS:
            assert source not in page, (path.name, source)


def test_about_is_a_reader_facing_introduction_not_a_project_history() -> None:
    page = _read(ABOUT)
    assert "One muffin pan" in page and "Six opinions" in page
    assert "Monday" in page and "Sunday" in page
    assert "Margaret Chen" in page and "Ria Castillo" in page
    assert "publishes automatically, without a person approving each recipe" in page
    assert page.count('<h3 class="about-team__name">') == 6
    assert '<h2 class="about-team__name">' not in page
    assert "Read the recipe. Stay for the argument." in page
    assert "2026-" not in page


def test_engineering_index_explains_the_actual_stack() -> None:
    page = _read(INDEX)
    for technology in ("FastAPI", "object storage", "static HTML", "Vercel"):
        assert technology in page
    assert "Monday-through-Sunday" in page
    assert "One author, the day&apos;s roster" in page
    assert "participating characters&apos; biographies" in page
    assert "One scene, six characters" not in page
    assert "one recipe safely onto the internet every Sunday" in page
    assert '<h3 class="engineering-list__title">' in page
    assert '<h2 class="engineering-list__title">' not in page
    assert "writes its result to shared episode state" in page
    assert "blocked when the work before it is incomplete" not in page
    assert "Tuesday:</strong> review the recipe" in page
    assert "revise the food" not in page
    assert "Blob-first recipe pages, committed fallback" in page
    assert "Recipe-detail requests go through FastAPI" in page
    assert "serves verified Blob HTML first" in page
    assert "Reader requests go through FastAPI" not in page
    assert "server fallback for newly published pages" not in page


def test_scene_author_inventory_matches_the_production_prompt() -> None:
    page = _read(POST)
    assert "biography, voice reference, example lines, and recent memories" in page
    assert "example lines, relationships, and recent memories" not in page
    assert "day's task, earlier scenes" not in page
    assert "day's task, the conversation so far" not in page
    assert "same character material" not in page
    assert "single pass" not in page
    assert "One call per scene" not in page
    assert "One author per scene" in page
    assert "six turns assembled into a conversation" not in page
    assert "multiple turns assembled into a conversation" in page


def test_engineering_index_uses_layer_labels_and_bottom_weighted_section_spacing() -> None:
    page = _read(INDEX)
    for layer in range(1, 5):
        assert f'<p class="engineering-stack__number">Layer {layer}</p>' in page
    assert '<p class="engineering-stack__number">Day ' not in page
    css = _read(SRC / "assets" / "site.css")
    assert re.search(r"\.engineering-index\s*>\s*section\s*\{[^}]*padding-bottom:\s*4rem", css)
    assert re.search(
        r"\.engineering-index\s*>\s*section\s*\+\s*section\s*\{[^}]*padding-top:\s*0\s*;",
        css,
    )
    assert re.search(
        r"\.engineering-index section\s*>\s*\.section-kicker\s*\{[^}]*margin-bottom:\s*0\.35rem",
        css,
    )
    assert re.search(
        r"\.engineering-index section\s*>\s*\.about-heading\s*\{[^}]*margin:\s*0 0 1\.5rem",
        css,
    )
    assert re.search(r"\.engineering-index\s+\.engineering-stack\s*\{[^}]*margin:\s*0\s*;", css)
    assert re.search(r"\.engineering-index\s+\.engineering-list\s*\{[^}]*margin:\s*0\s*;", css)
    assert re.search(
        r"\.engineering-index\s*>\s*\.about-disclosure\s*\{[^}]*margin-top:\s*0\s*;",
        css,
    )
    assert re.search(r"\.engineering-stack__card\s*\{[^}]*padding-bottom:\s*1\.875rem", css)
    assert re.search(r"\.engineering-stack__number\s*\{[^}]*margin-bottom:\s*0\.2rem", css)
    assert re.search(r"\.engineering-stack__card h3\s*\{[^}]*margin-bottom:\s*0\.35rem", css)
    assert ".engineering-post > h2 {" in css
    assert ".engineering-post h2 {" not in css


def test_one_author_result_keeps_its_caveats() -> None:
    """bf44248 is one same-week judge result, and the Monday human comparison
    was a 7-7 split; neither page may present them as more than that."""
    page = _read(POST)
    assert "1 of 6 days" in page and "6 of 6" in page
    assert "It is not proof" in page
    assert re.search(r"7 to 7|7 for the author and 7", page)
    assert "14 Monday opening hooks" in page
    assert "do not establish a whole-meeting preference" in page
    assert "7 of 7" not in page and "six of six" not in page


def test_per_line_path_is_described_as_separate_model_calls() -> None:
    """Before one author, each speaking character's line was its own model
    call (DIALS.md 2(c); the per-line path bf44248 switched off)."""
    assert "separate model call" in _read(POST)


def test_dialogue_audit_numbers_and_conclusion_stay_narrow() -> None:
    page = _read(POST)
    assert "917 published lines" in page
    assert "24 weeks" in page
    assert "Of thirty-six planned signature phrases, one appeared once" in page
    assert "one author is more reliable under the current judge" in page

def test_engineering_index_is_discoverable() -> None:
    canonical = "https://muffinpanrecipes.com/engineering"
    sitemap = render_sitemap([])
    committed_sitemap = _read(SRC / "sitemap.xml")
    assert f"<loc>{canonical}</loc>" in sitemap
    assert f"<loc>{canonical}</loc>" in committed_sitemap
    assert f"<loc>{POST_URL}</loc>" in sitemap
    assert f"<loc>{POST_URL}</loc>" in committed_sitemap
    about = _read(ABOUT)
    footer = about[about.index("<footer") : about.index("</footer>")]
    assert 'href="/engineering"' in footer


_FORBIDDEN = re.compile(
    r"/Users/|/home/|~/|\bMac ?Mini\b|MacBook|doppler|secret|api[_ -]?key|token"
    r"|BLOB_READ_WRITE|sk-[A-Za-z0-9]|\bPR #|\bcard #|#\d{3,}|\$\d",
    re.IGNORECASE,
)


def _forbidden_match(text: str) -> str | None:
    """Return the first private path, machine name, tracker number, cost or
    key-material string in text, or None."""
    match = _FORBIDDEN.search(text)
    return match.group(0) if match else None


def test_history_pages_have_no_private_paths_or_secrets() -> None:
    """Scan visible copy and markup of all three history pages."""
    assert _forbidden_match('<p class="about-copy">See /Users/someone/projects/site.</p>') == "/Users/"
    for path in (ABOUT, INDEX, POST):
        found = _forbidden_match(_read(path))
        assert found is None, f"{path.name} contains {found!r}"
