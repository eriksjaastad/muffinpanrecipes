"""`/` and `/recipes/<slug>` serve Blob first and fall back to committed pages."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.admin import episode_routes


class _Storage:
    def __init__(self, pages: dict[str, str]):
        self.pages = pages

    def load_page(self, path: str):
        return self.pages.get(path)


def _client(monkeypatch, pages: dict[str, str]) -> TestClient:
    monkeypatch.setattr(episode_routes, "storage", _Storage(pages))
    app = FastAPI()
    app.include_router(episode_routes.router)
    return TestClient(app)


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


def test_homepage_serves_committed_page_when_catalog_has_no_usable_recipes(monkeypatch):
    client = _client(monkeypatch, {"pages/recipes.json": '{"recipes": []}'})

    assert client.get("/").text == episode_routes._committed_page("index.html")


def test_recipe_page_prefers_blob_over_the_committed_page(monkeypatch):
    slug = "baked-oatmeal-cups"  # committed under src/recipes/
    client = _client(monkeypatch, {f"pages/recipes/{slug}/index.html": "<html>blob hero</html>"})

    assert "blob hero" in client.get(f"/recipes/{slug}").text


def test_recipe_page_falls_back_to_the_committed_page_without_blob(monkeypatch):
    slug = "baked-oatmeal-cups"
    client = _client(monkeypatch, {})

    assert client.get(f"/recipes/{slug}").text == episode_routes._committed_page(
        "recipes", slug, "index.html"
    )


@pytest.mark.parametrize("slug", ["%2e%2e", "Index.HTML"])
def test_recipe_slug_cannot_read_outside_committed_recipe_pages(monkeypatch, slug):
    client = _client(monkeypatch, {})

    response = client.get(f"/recipes/{slug}")

    assert response.status_code == 404
