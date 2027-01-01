"""Uploading, replacing, listing and deleting pages."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from starlette.types import Message, Scope

from app.config import Settings
from app.main import app

from .conftest import API_KEY, AUTH, BASE_URL, LIMIT

TOO_LARGE = {"detail": f"payload too large (limit {LIMIT} bytes)"}

MULTIPART = {"Content-Type": "multipart/form-data; boundary=B"}
PART_HEAD = (
    b'--B\r\nContent-Disposition: form-data; name="file"; filename="a.html"\r\n\r\n'
)
PART_TAIL = b"\r\n--B--\r\n"


def multipart_body(total: int) -> bytes:
    """A one-file multipart body that is exactly ``total`` bytes long."""
    return PART_HEAD + b"x" * (total - len(PART_HEAD) - len(PART_TAIL)) + PART_TAIL


def chunked(body: bytes) -> Iterator[bytes]:
    """Passing an iterator makes the client send no Content-Length."""
    yield body


def stored(settings: Settings) -> list[str]:
    return sorted(path.name for path in settings.data_dir.iterdir())


# --- creating pages ------------------------------------------------------- #
def test_raw_uploads_get_sequential_slugs(client: TestClient) -> None:
    first = client.post("/api/upload", content=b"<p>1", headers=AUTH)
    second = client.post("/api/upload", content=b"<p>22", headers=AUTH)

    assert first.status_code == 201
    assert first.json() == {
        "slug": "html-1",
        "url": f"{BASE_URL}/html-1",
        "size": 4,
        "created": True,
        "protected": False,
    }
    assert second.json()["slug"] == "html-2"
    assert client.get("/html-2").content == b"<p>22"


def test_slug_from_query_header_or_form_field(client: TestClient) -> None:
    query = client.post("/api/upload?slug=by-query", content=b"x", headers=AUTH)
    header = client.post(
        "/api/upload", content=b"x", headers=AUTH | {"Slug": "by-header"}
    )
    form = client.post(
        "/api/upload",
        files={"file": ("a.html", b"<h1>form")},
        data={"slug": "by-form"},
        headers=AUTH,
    )

    assert [r.status_code for r in (query, header, form)] == [201, 201, 201]
    slugs = [r.json()["slug"] for r in (query, header, form)]
    assert slugs == ["by-query", "by-header", "by-form"]
    assert client.get("/by-form").content == b"<h1>form"


def test_existing_slug_is_a_conflict(client: TestClient) -> None:
    client.post("/api/upload?slug=page", content=b"original", headers=AUTH)
    response = client.post("/api/upload?slug=page", content=b"other", headers=AUTH)

    assert response.status_code == 409
    assert client.get("/page").content == b"original"


@pytest.mark.parametrize("slug", ["../x", "a.b", "-x", "api", "mcp", "x" * 65])
def test_invalid_slug_is_rejected(
    client: TestClient, settings: Settings, slug: str
) -> None:
    response = client.post(
        "/api/upload", params={"slug": slug}, content=b"x", headers=AUTH
    )

    assert response.status_code == 400
    assert stored(settings) == []


@pytest.mark.parametrize("slug", ["page%0A", "api%0A"])
def test_slug_with_trailing_newline_is_rejected(
    client: TestClient, settings: Settings, slug: str
) -> None:
    response = client.put(f"/api/files/{slug}", content=b"x", headers=AUTH)

    assert response.status_code == 400
    assert stored(settings) == []


def test_empty_upload_is_rejected(client: TestClient) -> None:
    assert client.post("/api/upload", content=b"", headers=AUTH).status_code == 400


def test_put_creates_then_replaces(client: TestClient) -> None:
    created = client.put("/api/files/page", content=b"one", headers=AUTH)
    replaced = client.put("/api/files/page", content=b"three", headers=AUTH)

    assert created.status_code == replaced.status_code == 200
    assert replaced.json() == {
        "slug": "page",
        "url": f"{BASE_URL}/page",
        "size": 5,
        "protected": False,
    }
    assert client.get("/page").content == b"three"


def test_file_limit_blocks_new_pages_but_not_replacements(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_files", 1)
    client.put("/api/files/page", content=b"one", headers=AUTH)

    assert client.post("/api/upload", content=b"x", headers=AUTH).status_code == 507
    assert client.put("/api/files/new", content=b"x", headers=AUTH).status_code == 507
    assert client.put("/api/files/page", content=b"2", headers=AUTH).status_code == 200


# --- malformed multipart -------------------------------------------------- #
def test_multipart_needs_exactly_one_file(client: TestClient) -> None:
    missing = client.post("/api/upload", files={"other": ("a", b"x")}, headers=AUTH)
    two = client.post(
        "/api/upload",
        files=[("file", ("a", b"x")), ("file", ("b", b"y"))],
        headers=AUTH,
    )

    assert missing.status_code == two.status_code == 400
    assert "'file' field" in missing.json()["detail"]


# --- the size limit ------------------------------------------------------- #
@pytest.mark.parametrize("send_chunked", [False, True])
@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize(
    ("method", "path", "success"),
    [("POST", "/api/upload", 201), ("PUT", "/api/files/page", 200)],
)
def test_size_limit_is_exact(
    client: TestClient,
    settings: Settings,
    method: str,
    path: str,
    success: int,
    multipart: bool,
    send_chunked: bool,
) -> None:
    """The limit covers the whole request body, however it is sent."""

    def upload(size: int) -> tuple[int, dict]:
        body = multipart_body(size) if multipart else b"x" * size
        response = client.request(
            method,
            path,
            content=chunked(body) if send_chunked else body,
            headers=AUTH | (MULTIPART if multipart else {}),
        )
        return response.status_code, response.json()

    assert upload(LIMIT + 1) == (413, TOO_LARGE)
    assert stored(settings) == []
    assert upload(LIMIT)[0] == success


def test_chunked_multipart_stops_reading_at_the_limit(settings: Settings) -> None:
    """An upload of undeclared size is refused mid-stream, not after storing it all.

    TestClient buffers the body before sending it, so this drives the ASGI app
    directly and counts how much of an oversized upload it actually reads.
    """
    chunk = b"x" * 1_000
    available = 100 * LIMIT
    read = 0
    sent: list[Message] = []

    async def receive() -> Message:
        nonlocal read
        body = chunk if read else PART_HEAD + chunk
        read += len(body)
        return {"type": "http.request", "body": body, "more_body": read < available}

    async def send(message: Message) -> None:
        sent.append(message)

    headers = AUTH | MULTIPART | {"Transfer-Encoding": "chunked"}
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/upload",
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("testclient", 1),
        "server": ("testserver", 80),
    }
    asyncio.run(app(scope, receive, send))

    assert sent[0]["status"] == 413
    assert read <= LIMIT + len(PART_HEAD) + len(chunk)
    assert stored(settings) == []


# --- listing and deleting ------------------------------------------------- #
def test_list_is_sorted_and_paginated(client: TestClient) -> None:
    for slug in ("b", "a", "c"):
        client.put(f"/api/files/{slug}", content=b"x", headers=AUTH)

    everything = client.get("/api/files", headers=AUTH).json()
    page = client.get("/api/files?limit=1&offset=1", headers=AUTH).json()

    assert [f["slug"] for f in everything["files"]] == ["a", "b", "c"]
    assert [f["slug"] for f in page["files"]] == ["b"]
    assert (page["total"], page["count"]) == (3, 1)
    assert page["files"][0]["url"] == f"{BASE_URL}/b"


@pytest.mark.parametrize("query", ["limit=0", "limit=1001", "offset=-1", "limit=x"])
def test_list_rejects_bad_pagination(client: TestClient, query: str) -> None:
    assert client.get(f"/api/files?{query}", headers=AUTH).status_code == 422


def test_delete(client: TestClient) -> None:
    client.put("/api/files/page", content=b"x", headers=AUTH)
    deleted = client.delete("/api/files/page", headers=AUTH)

    assert deleted.json() == {"deleted": "page"}
    assert client.get("/page").status_code == 404
    assert client.delete("/api/files/page", headers=AUTH).status_code == 404


def test_urls_use_the_request_host_without_base_url(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "base_url", "")
    response = client.post(
        "/api/upload", content=b"x", headers={"Authorization": f"Bearer {API_KEY}"}
    )
    assert response.json()["url"] == "http://testserver/html-1"
