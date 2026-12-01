"""Safety and determinism tests for the static reader build."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager

import pytest

from backend.publishing.site_builder import (
    ExistingPageMutationError,
    SiteBuildError,
    StaticSiteBuilder,
)


def _episode(episode_id: str = "2026-W34") -> dict:
    return {
        "episode_id": episode_id,
        "published_at": "2026-08-30T12:00:00+00:00",
        "stages": {
            "monday": {
                "status": "complete",
                "recipe_data": {
                    "title": "Kimchi Cheddar Rice Cups",
                    "description": "Crisp rice cups with kimchi and cheddar.",
                    "category": "savory",
                    "ingredients": [{"amount": "1 cup", "item": "rice"}],
                    "instructions": ["Mix the filling.", "Bake until crisp."],
                },
            },
            "sunday": {"status": "complete"},
        },
    }


class FakeStorage:
    def __init__(self, episode: dict | None = None, catalog: list[dict] | None = None):
        self.prefix = ""
        self.episode = episode or _episode()
        self.catalog = catalog or [{"slug": "existing-cup", "title": "Existing Cup"}]
        self.saved_pages: list[str] = []
        self.scope_values: list[str] = []

    def _has_cloud(self):
        return True

    @contextmanager
    def prefix_scope(self, prefix: str):
        previous = self.prefix
        self.prefix = prefix
        self.scope_values.append(prefix)
        try:
            yield
        finally:
            self.prefix = previous

    def load_page(self, pathname: str):
        if pathname == "pages/recipes.json":
            return json.dumps({"recipes": self.catalog})
        return None

    def load_page_verified(self, pathname: str):
        return self.load_page(pathname)

    def load_episode(self, episode_id: str):
        return self.episode if episode_id == self.episode["episode_id"] else None

    def load_episode_strict(self, episode_id: str):
        return self.load_episode(episode_id)

    def list_episodes(self):
        return [self.episode]

    def list_episodes_strict(self):
        return self.list_episodes()

    def save_page(self, pathname: str, content: str):
        self.saved_pages.append(pathname)
        raise AssertionError("static builds must not write reader pages to storage")


def _write_local_sources(project_root):
    source_dir = project_root / "src"
    source_dir.mkdir()
    (source_dir / "recipes.json").write_text(
        json.dumps({"recipes": [{"slug": "local-cup", "title": "Local Cup"}]}),
        encoding="utf-8",
    )
    (source_dir / "seed_recipes.json").write_text(
        json.dumps(
            {
                "seed-cup": {
                    "image": "",
                    "recipe_data": {
                        "title": "Seed Cup",
                        "description": "A seed recipe.",
                        "category": "savory",
                        "ingredients": ["1 cup rice"],
                        "instructions": ["Bake."],
                    },
                }
            }
        ),
        encoding="utf-8",
    )


def test_incremental_build_refuses_existing_mutations_before_any_write(tmp_path):
    _write_local_sources(tmp_path)
    storage = FakeStorage()
    output = tmp_path / "site"
    existing = output / "recipes" / "kimchi-cheddar-rice-cups" / "index.html"
    existing.parent.mkdir(parents=True)
    existing.write_text("old page", encoding="utf-8")

    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=output,
        storage_client=storage,
    )
    with pytest.raises(ExistingPageMutationError) as error:
        builder.build(["2026-W34"])

    assert "recipes/kimchi-cheddar-rice-cups/index.html" in error.value.paths
    assert existing.read_text(encoding="utf-8") == "old page"
    assert not (output / "recipes.json").exists()
    assert storage.saved_pages == []
    assert storage.prefix == ""


def test_deployment_build_requires_cloud_recipe_sources(tmp_path):
    _write_local_sources(tmp_path)
    storage = FakeStorage()
    storage._has_cloud = lambda: False

    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        storage_client=storage,
        require_cloud=True,
    )

    with pytest.raises(SiteBuildError, match="BLOB_READ_WRITE_TOKEN"):
        builder.build(["2026-W34"])


def test_full_rebuild_writes_local_artifacts_and_never_blob_pages(tmp_path):
    _write_local_sources(tmp_path)
    storage = FakeStorage()
    output = tmp_path / "preview"
    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=output,
        full_rebuild=True,
        storage_client=storage,
        storage_prefix="preview/",
    )

    result = builder.build(["2026-W34"])

    assert result.full_rebuild is True
    assert "recipes.json" in result.written
    assert "recipes/kimchi-cheddar-rice-cups/index.html" in result.written
    assert (output / "recipes.json").is_file()
    assert (output / "recipes" / "kimchi-cheddar-rice-cups" / "index.html").is_file()
    assert storage.saved_pages == []
    assert storage.scope_values == ["preview/"]
    assert storage.prefix == ""


def test_second_incremental_build_is_byte_stable(tmp_path):
    _write_local_sources(tmp_path)
    storage = FakeStorage()
    output = tmp_path / "site"
    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=output,
        storage_client=storage,
    )

    first = builder.build(["2026-W34"])
    second = builder.build(["2026-W34"])

    assert first.written
    assert second.written == []
    assert set(second.unchanged) == set(first.written)


def test_a_new_recipe_rewrites_related_links_and_listings_but_not_this_week(tmp_path):
    # #8192: every publish moves other pages' related links and grows the
    # listings, and the routine build refused all of it.
    _write_local_sources(tmp_path)
    storage = FakeStorage()
    output = tmp_path / "site"
    builder = StaticSiteBuilder(project_root=tmp_path, output_dir=output, storage_client=storage)
    builder.build(["2026-W34"])
    page = output / "recipes" / "kimchi-cheddar-rice-cups" / "index.html"
    this_week = output / "this-week" / "index.html"
    this_week.write_text("committed copy", encoding="utf-8")
    storage.catalog = [*storage.catalog, {"slug": "new-cup", "title": "New Cup"}]

    result = builder.build(["2026-W34"])

    assert '<a href="/recipes/new-cup">' in page.read_text(encoding="utf-8")
    assert {
        "recipes/kimchi-cheddar-rice-cups/index.html",
        "index.html",
        "recipes/index.html",
        "recipes.json",
        "sitemap.xml",
    } <= set(result.written)
    assert this_week.read_text(encoding="utf-8") == "committed copy"


def test_missing_seed_source_fails_before_writing(tmp_path):
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    (source_dir / "recipes.json").write_text(
        json.dumps({"recipes": [{"slug": "local-cup"}]}), encoding="utf-8"
    )

    with pytest.raises(SiteBuildError, match="seed recipe source is missing"):
        StaticSiteBuilder(
            project_root=tmp_path,
            output_dir=tmp_path / "site",
            storage_client=FakeStorage(),
        ).build(["2026-W34"])
    assert not (tmp_path / "site" / "recipes.json").exists()

def test_cloud_catalog_failure_does_not_fall_back_to_local_catalog(tmp_path):
    _write_local_sources(tmp_path)

    class BrokenCloudStorage(FakeStorage):
        def load_page(self, pathname):
            raise OSError("cloud unavailable")

    with pytest.raises(SiteBuildError, match="cloud recipe catalog"):
        StaticSiteBuilder(
            project_root=tmp_path,
            output_dir=tmp_path / "site",
            storage_client=BrokenCloudStorage(),
        ).build(["2026-W34"])
    assert not (tmp_path / "site" / "recipes.json").exists()


def test_no_cloud_uses_validated_local_sources(tmp_path):
    _write_local_sources(tmp_path)

    class LocalStorage(FakeStorage):
        def _has_cloud(self):
            return False

        def load_page(self, pathname):
            raise AssertionError("no-cloud builds use local sources directly")

    result = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        full_rebuild=True,
        storage_client=LocalStorage(),
    ).build(["2026-W34"])
    assert "recipes.json" in result.written


def test_pre_episode_id_catalog_entry_is_adopted_not_duplicated(tmp_path):
    """#6688: a catalog entry published before the pipeline stamped
    episode_id used to be re-added under a "<slug>-2026-wNN" alias because
    the old dedup keyed on episode_id alone, which no pre-stamp entry has.
    Same slug (an exact identity match, per _catalog_duplicate_reason) must
    adopt the existing row instead of minting a second page for it."""
    _write_local_sources(tmp_path)
    storage = FakeStorage(
        catalog=[{"slug": "kimchi-cheddar-rice-cups", "title": "Kimchi Cheddar Rice Cups"}]
    )
    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        full_rebuild=True,
        storage_client=storage,
    )

    result = builder.build(["2026-W34"])

    catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
    slugs = [r["slug"] for r in catalog["recipes"]]
    assert slugs.count("kimchi-cheddar-rice-cups") == 1
    assert not any(slug.endswith("-2026-w34") for slug in slugs)
    adopted = next(r for r in catalog["recipes"] if r["slug"] == "kimchi-cheddar-rice-cups")
    assert adopted["episode_id"] == "2026-W34"
    assert "recipes/kimchi-cheddar-rice-cups/index.html" in result.written
    assert not any(path.endswith("-2026-w34/index.html") for path in result.written)


def test_two_different_episodes_that_would_share_a_slug_both_get_pages(tmp_path):
    """A slug collision between two genuinely different episodes (no shared
    identity) must still fall through to the old suffixing behavior — dedup
    must never merge two real recipes onto one page."""
    _write_local_sources(tmp_path)
    first = _episode("2026-W10")
    second = _episode("2026-W11")
    second["stages"]["monday"]["recipe_data"]["description"] = "A completely different filling."
    second["stages"]["monday"]["recipe_data"]["ingredients"] = [{"amount": "2 cups", "item": "beans"}]

    class TwoEpisodeStorage(FakeStorage):
        def load_episode(self, episode_id):
            return {"2026-W10": first, "2026-W11": second}.get(episode_id)

        def list_episodes(self):
            return [first, second]

    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        full_rebuild=True,
        storage_client=TwoEpisodeStorage(catalog=[{"slug": "unrelated-cup", "title": "Unrelated Cup"}]),
    )

    builder.build(["2026-W10", "2026-W11"])

    catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
    slugs = {r["slug"] for r in catalog["recipes"]}
    kimchi_slugs = {slug for slug in slugs if slug.startswith("kimchi-cheddar-rice-cups")}
    assert "kimchi-cheddar-rice-cups" in kimchi_slugs
    assert len(kimchi_slugs) == 2, f"expected two distinct pages, got {kimchi_slugs}"


def test_heuristic_duplicate_match_logs_a_warning(tmp_path, caplog):
    """Slug/recipe_id/episode_id are exact identity; an image-key match is a
    heuristic. A false positive there silently merges two real recipes onto
    one page, so it must be loud (warning), not quiet (info) like the exact
    matches above."""
    _write_local_sources(tmp_path)
    episode = _episode("2026-W34")
    episode["image_urls"] = ["/blob-images/abc123/round_1/hero.png"]
    storage = FakeStorage(
        episode=episode,
        catalog=[
            {
                "slug": "old-name-for-this-cup",
                "title": "Old Name For This Cup",
                "image": "/blob-images/abc123/round_1/hero.png",
            }
        ],
    )
    builder = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        full_rebuild=True,
        storage_client=storage,
    )

    with caplog.at_level(logging.WARNING):
        result = builder.build(["2026-W34"])

    assert any("heuristic match" in record.getMessage() for record in caplog.records)
    catalog = json.loads((tmp_path / "site" / "recipes.json").read_text(encoding="utf-8"))
    slugs = [r["slug"] for r in catalog["recipes"]]
    assert slugs.count("old-name-for-this-cup") == 1
    assert "kimchi-cheddar-rice-cups" not in slugs
    assert "recipes/old-name-for-this-cup/index.html" in result.written


def test_storage_without_cloud_probe_uses_local_sources(tmp_path):
    _write_local_sources(tmp_path)

    class LocalStorageWithoutProbe(FakeStorage):
        _has_cloud = None

        def load_page(self, pathname):
            raise AssertionError("no-cloud builds use local sources directly")

    result = StaticSiteBuilder(
        project_root=tmp_path,
        output_dir=tmp_path / "site",
        full_rebuild=True,
        storage_client=LocalStorageWithoutProbe(),
    ).build(["2026-W34"])
    assert "recipes.json" in result.written


def test_heuristic_collision_with_a_differently_owned_row_is_logged(caplog):
    """Two distinct live episodes colliding on content/image get separate pages —
    correct — but that collision must be visible before the promote (review
    finding, 2026-09-05); this was the one silent branch."""
    import logging

    from backend.publishing.site_builder import StaticSiteBuilder

    shared = "https://gtczmjysc51nh8fq.public.blob.vercel-storage.com/images/shared/round_1/macro_closeup.png"
    catalog = {"recipes": [{
        "slug": "muffin-cups", "title": "Muffin Cups", "episode_id": "2026-W10",
        "image": "/blob-images/shared/round_1/macro_closeup.webp",
    }]}
    episodes = [
        {"episode_id": "2026-W10", "image_urls": [shared],
         "stages": {"monday": {"recipe_data": {"title": "Muffin Cups", "description": "a"}}}},
        {"episode_id": "2026-W41", "image_urls": [shared],
         "stages": {"monday": {"recipe_data": {"title": "Totally Different Cups", "description": "b"}}}},
    ]
    builder = StaticSiteBuilder.__new__(StaticSiteBuilder)
    builder.storage = type("S", (), {"get_image_url": lambda self, p: ""})()

    with caplog.at_level(logging.WARNING):
        recipes, slugs = builder._catalog_and_episode_slugs(catalog, {}, episodes)

    assert slugs["2026-W10"] == "muffin-cups"
    assert slugs["2026-W41"] != "muffin-cups"  # its own page, not a merge
    assert any("owned by episode 2026-W10" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]
