"""Public routes: hosted pages and the app's own assets."""

from __future__ import annotations

import json
from xml.etree import ElementTree

import pytest
import yaml
from fastapi.testclient import TestClient

from app import config
from app.security import RESERVED_SLUGS

from .conftest import AUTH


@pytest.mark.parametrize("path", ["/page", "/page.html"])
def test_hosted_page_is_public_and_sandboxed(client: TestClient, path: str) -> None:
    client.put("/api/files/page", content=b"<h1>hi", headers=AUTH)
    response = client.get(path)

    assert response.status_code == 200
    assert response.content == b"<h1>hi"
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert response.headers["content-security-policy"] == config.DEFAULT_CSP
    assert response.headers["cache-control"] == config.DEFAULT_CACHE_CONTROL
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/missing", "/bad.slug", "/api/missing"])
def test_unknown_paths_are_404(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    ("path", "content_type"),
    [
        ("/", "text/html"),
        ("/healthz", "text/plain"),
        ("/robots.txt", "text/plain"),
        ("/favicon.ico", "image/svg+xml"),
        ("/favicon.svg", "image/svg+xml"),
        ("/skill.md", "text/markdown"),
        ("/api/docs", "text/html"),
    ],
)
def test_app_routes_are_not_shadowed_by_pages(
    client: TestClient, path: str, content_type: str
) -> None:
    response = client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(content_type)


def test_admin_ui_cannot_be_framed(client: TestClient) -> None:
    policy = client.get("/").headers["content-security-policy"]
    assert "frame-ancestors 'none'" in policy


def test_openapi_lists_only_the_json_api(client: TestClient) -> None:
    schema = client.get("/api/openapi.json").json()

    assert set(schema["paths"]) == {
        "/api/login",
        "/api/logout",
        "/api/session",
        "/api/upload",
        "/api/files",
        "/api/files/{slug}",
        "/api/files/{slug}/stats",
        "/api/files/{slug}/password",
        "/api/folders",
        "/api/folders/{slug}",
        "/api/folders/{slug}/pages/{page_slug}",
        "/api/traces",
        "/api/traces/{trace_id}",
    }
    assert schema["paths"]["/api/files"]["get"]["security"] == [{"APIKeyHeader": []}]
    assert schema["paths"]["/api/traces"]["get"]["security"] == [{"APIKeyHeader": []}]
    # The trace body is described by hand; its references would not resolve here.
    assert "$defs" not in json.dumps(schema)


def test_bundled_skill_has_valid_frontmatter(client: TestClient) -> None:
    """Agents skip a skill whose YAML header doesn't parse, e.g. for a stray colon."""
    header = client.get("/skill.md").text.split("---")[1]
    assert set(yaml.safe_load(header)) == {"name", "description"}


def test_favicon_is_a_valid_image(client: TestClient) -> None:
    """Browsers show nothing at all for an SVG that isn't well-formed XML."""
    root = ElementTree.fromstring(client.get("/favicon.svg").content)
    assert root.tag == "{http://www.w3.org/2000/svg}svg"


def test_browsers_check_for_a_newer_ui_script(client: TestClient) -> None:
    """A cached script from the last release may not fit the new page."""
    script = client.get("/static/index.js")
    assert script.headers["cache-control"] == "no-cache"

    cached = {"If-None-Match": script.headers["etag"]}
    unchanged = client.get("/static/index.js", headers=cached)
    assert unchanged.status_code == 304
    assert unchanged.headers["cache-control"] == "no-cache"


def test_bundled_skill_names_every_reserved_slug(client: TestClient) -> None:
    skill = client.get("/skill.md").text
    missing = {slug for slug in RESERVED_SLUGS if f"`{slug}`" not in skill}
    assert missing == set()
