from backend.utils.discord import build_image_revision_url, build_recipe_review_url


def test_build_recipe_review_url_defaults_to_admin_path():
    url = build_recipe_review_url("abc123", base_url="http://localhost:8000")
    assert url == "http://localhost:8000/admin/recipes/abc123"


def test_build_image_revision_url_points_at_historical_review_page():
    assert build_image_revision_url(
        "classic-blueberry-muffins", base_url="https://muffinpanrecipes.com"
    ) == "https://muffinpanrecipes.com/admin/recipes/classic-blueberry-muffins/images"
