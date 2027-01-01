"""Folders together with page passwords, READ_KEYS and the body limit."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from .conftest import AUTH, BASE_URL, READ_AUTH

JSON = {"Content-Type": "application/json"}


@pytest.fixture
def folder(client: TestClient) -> TestClient:
    """A folder "team" with a public page and one that has a password."""
    client.post("/api/folders", json={"slug": "team"}, headers=AUTH).raise_for_status()
    for slug, data in (("open", {}), ("secret", {"password": "correct horse"})):
        client.put(
            f"/api/files/{slug}",
            files={"file": ("a.html", b"<p>text")},
            data=data,
            headers=AUTH,
        ).raise_for_status()
        client.put(f"/api/folders/team/pages/{slug}", headers=AUTH).raise_for_status()
    return client


def test_locked_page_stays_locked_in_a_folder(folder: TestClient) -> None:
    [listed] = folder.get("/api/folders", headers=AUTH).json()["folders"]
    assert listed["url"] == f"{BASE_URL}/f/team"
    assert listed["pages"] == [
        {"slug": "open", "url": f"{BASE_URL}/open", "size": 7, "protected": False},
        {"slug": "secret", "url": f"{BASE_URL}/secret", "size": 7, "protected": True},
    ]
    assert 'href="/secret"' in folder.get("/f/team").text
    assert folder.get("/open").status_code == 200
    assert folder.get("/secret").status_code == 401


def test_password_change_keeps_the_folder(folder: TestClient) -> None:
    path = "/api/files/secret/password"
    folder.delete(path, headers=AUTH).raise_for_status()

    [listed] = folder.get("/api/folders", headers=AUTH).json()["folders"]
    assert [page["protected"] for page in listed["pages"]] == [False, False]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/folders"),
        ("POST", "/api/folders"),
        ("DELETE", "/api/folders/team"),
        ("PUT", "/api/folders/team/pages/open"),
        ("DELETE", "/api/folders/team/pages/open"),
    ],
)
def test_read_key_opens_no_folder_route(
    folder: TestClient, method: str, path: str
) -> None:
    assert folder.request(method, path, headers=READ_AUTH).status_code == 401


def test_key_is_checked_before_the_body(client: TestClient) -> None:
    refused = client.post("/api/folders", content=b"{bad", headers=JSON)
    assert refused.status_code == 401


def test_large_folder_body_is_refused(client: TestClient) -> None:
    body = b'{"slug": "' + b"x" * 100_000 + b'"}'
    response = client.post("/api/folders", content=body, headers=AUTH | JSON)
    assert response.status_code == 413
    assert "payload too large" in response.json()["detail"]


@pytest.mark.parametrize("body", [b"", b"{bad", b"[]", b"{}", b'{"slug": 1}'])
def test_bad_folder_body_explains_itself(client: TestClient, body: bytes) -> None:
    response = client.post("/api/folders", content=body, headers=AUTH | JSON)
    assert response.status_code == 400
    assert "slug" in response.json()["detail"]


def test_folder_prefix_is_reserved(client: TestClient) -> None:
    assert client.put("/api/files/f", content=b"x", headers=AUTH).status_code == 400
