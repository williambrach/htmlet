"""Folders together with page passwords, READ_KEYS, the body limit and parallel changes."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import folders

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


def test_folder_page_marks_locked_pages_and_counts(folder: TestClient) -> None:
    body = folder.get("/f/team").text
    public, locked = body.split('href="/open"')[1].split('href="/secret"')
    assert "#i-lock" not in public.split("</li>")[0]
    assert "#i-lock" in locked.split("</li>")[0]
    assert "<span>2 pages</span>" in body

    folder.delete("/api/files/secret", headers=AUTH).raise_for_status()
    assert "<span>1 page</span>" in folder.get("/f/team").text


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


def test_page_deleted_while_it_is_added_leaves_nothing_behind(
    folder: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise a later page with that name would show up in the public folder."""
    assign = folders.assign

    def delete_then_assign(slug: str, page: str) -> bool:
        folder.delete(f"/api/files/{page}", headers=AUTH).raise_for_status()
        return assign(slug, page)

    monkeypatch.setattr(folders, "assign", delete_then_assign)
    response = folder.put("/api/folders/team/pages/open", headers=AUTH)
    assert response.status_code == 404

    folder.put("/api/files/open", content=b"new", headers=AUTH).raise_for_status()
    assert 'href="/open"' not in folder.get("/f/team").text


def test_listing_survives_a_folder_made_meanwhile(
    folder: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect = folders._connect

    class Interrupted:
        """A connection where someone else adds a folder before the second query."""

        def __init__(self, db: Any) -> None:  # noqa: ANN401
            self.db = db
            self.queries = 0

        def execute(self, *args: Any) -> Any:  # noqa: ANN401
            self.queries += 1
            if self.queries == 2:
                with connect() as other:
                    other.execute("INSERT INTO folders VALUES ('late')")
                    other.execute("INSERT INTO folder_pages VALUES ('page', 'late')")
            return self.db.execute(*args)

    @contextmanager
    def interrupted() -> Iterator[Interrupted]:
        with connect() as db:
            yield Interrupted(db)

    monkeypatch.setattr(folders, "_connect", interrupted)
    assert folders.list_all() == [folders.Folder("team", ["open", "secret"])]


def test_empty_folders_are_listed_in_order(client: TestClient) -> None:
    for slug in ("b", "a"):
        client.post("/api/folders", json={"slug": slug}, headers=AUTH)
    assert folders.list_all() == [folders.Folder("a", []), folders.Folder("b", [])]
