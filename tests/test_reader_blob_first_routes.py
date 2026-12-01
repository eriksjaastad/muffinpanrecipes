"""`/` and `/recipes/<slug>` serve Blob first and fall back to committed pages."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.admin import episode_routes


class _Storage:
    """Cacheful fake: load_page serves the stale warm-process cache first,
    load_page_verified reads the current Blob body; both record every lookup."""

    def __init__(self, pages: dict[str, str], stale: dict[str, str] | None = None):
        self.pages = pages
        self.stale = stale or {}
        self.lookups: list[str] = []
        self.verified_lookups: list[str] = []

    def load_page(self, path: str):
        self.lookups.append(path)
        return self.stale.get(path, self.pages.get(path))

    def load_page_verified(self, path: str):
        self.lookups.append(path)
        self.verified_lookups.append(path)
        return self.pages.get(path)


def _client(monkeypatch, pages: dict[str, str], stale: dict[str, str] | None = None) -> TestClient:
    fake = _Storage(pages, stale)
    monkeypatch.setattr(episode_routes, "storage", fake)
    app = FastAPI()
    app.include_router(episode_routes.router)
    client = TestClient(app)
    client.storage = fake
    return client


def _catalog(image: str) -> str:
    return json.dumps({"recipes": [{
        "slug": "blob-only-cups", "title": "Blob Only Cups", "image": image,
        "description": "d", "category": "Sweet", "cuisine": "x",
    }]})


def test_homepage_bakes_the_hero_from_the_live_blob_catalog(monkeypatch):
    client = _client(monkeypatch, {"pages/recipes.json": _catalog("/blob-images/new/hero.webp")})

    body = client.get("/").text

    assert 'src="/blob-images/new/hero.webp"' in body  # no-JS hero, not JS-filled
    assert "Blob Only Cups" in body


def test_homepage_reads_the_verified_catalog_not_the_stale_page_cache(monkeypatch):
    client = _client(
        monkeypatch,
        {"pages/recipes.json": _catalog("/blob-images/new/hero.webp")},
        stale={"pages/recipes.json": _catalog("/blob-images/old/hero.webp")},
    )

    body = client.get("/").text

    assert "/blob-images/new/hero.webp" in body
    assert "/blob-images/old/hero.webp" not in body

@pytest.mark.parametrize("route", ["/recipes.json", "/recipes", "/sitemap.xml"])
def test_catalog_reader_routes_bypass_the_stale_page_cache(monkeypatch, route):
    client = _client(
        monkeypatch,
        {"pages/recipes.json": _catalog("/blob-images/new/hero.webp")},
        stale={"pages/recipes.json": _catalog("/blob-images/old/hero.webp")},
    )

    body = client.get(route).text

    assert "pages/recipes.json" in client.storage.verified_lookups
    assert "/blob-images/old/hero.webp" not in body



def test_recipe_page_reads_the_verified_blob_not_the_stale_page_cache(monkeypatch):
    path = "pages/recipes/blob-only-cups/index.html"
    client = _client(monkeypatch, {path: "<html>new hero</html>"}, stale={path: "<html>old hero</html>"})

    body = client.get("/recipes/blob-only-cups").text

    assert "new hero" in body
    assert "old hero" not in body


def test_homepage_serves_committed_page_when_catalog_has_no_usable_recipes(monkeypatch):
    client = _client(monkeypatch, {"pages/recipes.json": '{"recipes": []}'})

    assert client.get("/").text == episode_routes._committed_page("index.html")


def test_recipe_page_prefers_blob_over_the_committed_page(monkeypatch):
    slug = "baked-oatmeal-cups"  # committed under src/recipes/
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": "<html>blob hero</html>"})

    assert "blob hero" in client.get(f"/recipes/{slug}").text


def test_recipe_page_upgrades_legacy_blob_analytics_and_image_dimensions(monkeypatch):
    slug = "blob-only-cups"
    legacy = (
        "<html><head><title>Legacy</title></head><body>"
        '<img src="/blob-images/run/hero.png" alt="Hero">'
        '<img src="/blob-images/run/current.png" width="1536" height="1536">'
        "</body></html>"
    )
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": legacy})

    body = client.get(f"/recipes/{slug}").text

    assert body.count("googletagmanager.com/gtag/js") == 1
    assert body.count('width="1536" height="1536"') == 2


def test_recipe_page_replaces_a_lone_stale_legacy_dimension(monkeypatch):
    slug = "blob-only-cups"
    legacy = (
        '<html><head></head><body><img src="/blob-images/run/hero.png" '
        'width="99"></body></html>'
    )
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": legacy})

    body = client.get(f"/recipes/{slug}").text

    assert 'width="1536" height="1536"' in body
    assert 'width="99"' not in body


def test_recipe_page_does_not_guess_non_square_width_variant_height(monkeypatch):
    slug = "blob-only-cups"
    legacy = '<html><head></head><body><img src="/blob-images/run/hero-400w.webp"></body></html>'
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": legacy})

    body = client.get(f"/recipes/{slug}").text

    assert '<img src="/blob-images/run/hero-400w.webp">' in body
    assert 'width="400" height="400"' not in body


def test_recipe_page_does_not_confuse_data_attributes_for_dimensions(monkeypatch):
    slug = "blob-only-cups"
    legacy = (
        '<html><head></head><body>'
        '<img src="/blob-images/run/hero.png" data-width="400" data-height="200">'
        '</body></html>'
    )
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": legacy})

    body = client.get(f"/recipes/{slug}").text

    assert 'data-width="400" data-height="200" width="1536" height="1536"' in body


def test_recipe_page_replaces_unquoted_lone_dimension(monkeypatch):
    slug = "blob-only-cups"
    legacy = '<html><head></head><body><img src="/blob-images/run/hero.png" width=99></body></html>'
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": legacy})

    body = client.get(f"/recipes/{slug}").text

    assert body.count('width="1536"') == 1
    assert 'width=99' not in body


def test_recipe_page_falls_back_to_the_committed_page_without_blob(monkeypatch):
    slug = "baked-oatmeal-cups"
    client = _client(monkeypatch, {})

    assert client.get(f"/recipes/{slug}").text == episode_routes._committed_page(
        "recipes", slug, "index.html"
    )


@pytest.mark.parametrize("slug", ["%2e%2e", "Index.HTML", "..%2fsecret", "-lead"])
def test_invalid_recipe_slug_404s_before_any_storage_lookup(monkeypatch, slug):
    client = _client(monkeypatch, {})

    response = client.get(f"/recipes/{slug}")

    assert response.status_code == 404
    assert client.storage.lookups == []
