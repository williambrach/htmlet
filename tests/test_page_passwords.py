"""Setting, keeping and removing page passwords through the JSON API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from app import passwords, storage
from app.config import Settings

from .conftest import AUTH, BASE_URL

PASSWORD = "correct horse é"
OPEN = "page passwords need API_KEYS: on an open instance anyone could remove them"
RULE = "password must be 8 to 256 characters"
HTML = b"<h1>top secret"


def upload(
    client: TestClient,
    password: str | None = PASSWORD,
    path: str = "/api/upload",
    method: str = "POST",
    **fields: str,
) -> Response:
    data = fields if password is None else fields | {"password": password}
    return client.request(
        method, path, files={"file": ("a.html", HTML)}, data=data, headers=AUTH
    )


def opens(client: TestClient, slug: str, password: str = PASSWORD) -> bool:
    response = client.post(
        f"/api/unlock/{slug}", data={"password": password}, follow_redirects=False
    )
    return response.status_code == 303 and "set-cookie" in response.headers


def assert_locked(client: TestClient, slug: str) -> None:
    response = client.get(f"/{slug}")
    assert response.status_code == 401
    assert "top secret" not in response.text


def files(settings: Settings) -> list[str]:
    return sorted(path.name for path in settings.data_dir.iterdir())


@pytest.mark.parametrize(
    ("method", "path", "fields", "slug", "status"),
    [
        ("POST", "/api/upload", {}, "html-1", 201),
        ("POST", "/api/upload", {"slug": "report"}, "report", 201),
        ("PUT", "/api/files/report", {}, "report", 200),
    ],
)
def test_upload_with_password_is_never_public(
    client: TestClient,
    settings: Settings,
    method: str,
    path: str,
    fields: dict[str, str],
    slug: str,
    status: int,
) -> None:
    response = upload(client, path=path, method=method, **fields)

    assert response.status_code == status
    assert response.json()["protected"] is True
    assert files(settings) == [f"{slug}.locked"]
    assert_locked(client, slug)
    assert opens(client, slug)


def test_uploads_without_password_are_public(client: TestClient) -> None:
    posted = upload(client, None, slug="a")
    put = client.put("/api/files/b", content=HTML, headers=AUTH)
    listed = client.get("/api/files", headers=AUTH).json()["files"]

    assert posted.json()["protected"] is put.json()["protected"] is False
    assert [f["protected"] for f in listed] == [False, False]


def test_replace_without_password_keeps_it(client: TestClient) -> None:
    upload(client, slug="report")
    response = client.put("/api/files/report", content=b"new top secret", headers=AUTH)
    listed = client.get("/api/files", headers=AUTH).json()["files"]

    assert response.json()["protected"] is True
    assert listed[0]["protected"] is True
    assert_locked(client, "report")
    assert opens(client, "report")


@pytest.mark.parametrize("password", ["", "        ", "short"])
def test_blank_password_is_rejected(
    client: TestClient, settings: Settings, password: str
) -> None:
    for method, path in (("POST", "/api/upload"), ("PUT", "/api/files/page")):
        response = upload(client, password, path, method)
        assert (response.status_code, response.json()) == (400, {"detail": RULE})
    assert files(settings) == []


@pytest.mark.parametrize(
    ("query", "headers"),
    [
        ("?password=correct+horse", {}),
        ("?password=", {}),
        ("?Password=correct+horse", {}),
        ("", {"Password": "correct horse"}),
    ],
)
def test_password_in_the_url_is_rejected(
    client: TestClient, settings: Settings, query: str, headers: dict[str, str]
) -> None:
    for method, path in (("POST", "/api/upload"), ("PUT", "/api/files/page")):
        response = client.request(
            method, path + query, content=HTML, headers=AUTH | headers
        )
        assert response.status_code == 400
        assert "correct" not in response.text
    assert files(settings) == []


def test_misspelled_password_field_is_rejected(
    client: TestClient, settings: Settings
) -> None:
    response = upload(client, None, Password=PASSWORD)

    assert response.status_code == 400
    assert files(settings) == []


def test_content_type_case_does_not_drop_the_password(client: TestClient) -> None:
    body = (
        b'--B\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
        + HTML
        + b'\r\n--B\r\nContent-Disposition: form-data; name="password"\r\n\r\n'
        b"correct horse\r\n--B--\r\n"
    )
    headers = AUTH | {"Content-Type": "Multipart/Form-Data; boundary=B"}
    client.post("/api/upload?slug=page", content=body, headers=headers)

    assert client.get("/page").status_code != 200


def test_conflict_keeps_the_old_password(client: TestClient) -> None:
    upload(client, slug="report")
    response = upload(client, "another password", slug="report")

    assert response.status_code == 409
    assert opens(client, "report")
    assert not opens(client, "report", "another password")


def test_set_change_and_remove_a_password(client: TestClient) -> None:
    client.put("/api/files/report", content=HTML, headers=AUTH)
    url = "/api/files/report/password"
    expected = {"slug": "report", "url": f"{BASE_URL}/report", "protected": True}

    locked = client.put(url, json={"password": PASSWORD}, headers=AUTH)
    assert (locked.status_code, locked.json()) == (200, expected)
    assert_locked(client, "report")
    assert opens(client, "report")

    client.put(url, json={"password": "another password"}, headers=AUTH)
    assert not opens(client, "report")
    assert opens(client, "report", "another password")

    for _ in range(2):  # idempotent
        removed = client.delete(url, headers=AUTH)
        assert removed.json() == expected | {"protected": False}
    assert client.get("/report").content == HTML


def test_password_of_a_missing_page(client: TestClient, settings: Settings) -> None:
    url = "/api/files/missing/password"

    put = client.put(url, json={"password": PASSWORD}, headers=AUTH)
    assert put.status_code == 404
    assert client.delete(url, headers=AUTH).status_code == 404
    assert files(settings) == []


def test_password_routes_need_a_key_before_the_body(client: TestClient) -> None:
    url = "/api/files/report/password"

    assert client.put(url, content=b"x" * 100_000).status_code == 401
    assert client.delete(url).status_code == 401
    assert client.put(url, content=b"x" * 100_000, headers=AUTH).status_code == 413


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"\xff\xfe",
        b"[" * 60_000,
        b'["secretpw"]',
        b"{}",
        b'{"password": null}',
        b'{"password": 123456789}',
        b'{"password": "secretpw\\u0000"}',
        b'{"password": "secretpw\\udcff"}',
        b'{"password": "' + b"secretpw" * 40 + b'"}',
    ],
)
def test_password_never_appears_in_errors(client: TestClient, body: bytes) -> None:
    client.put("/api/files/report", content=HTML, headers=AUTH)
    response = client.put("/api/files/report/password", content=body, headers=AUTH)

    assert (response.status_code, response.json()) == (400, {"detail": RULE})
    assert client.get("/report").content == HTML


def test_open_instance_refuses_passwords(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.save_new("report", HTML, "scrypt$fake")
    monkeypatch.setattr(settings, "allow_anonymous", True)
    monkeypatch.setattr(settings, "api_keys", set())
    url = "/api/files/report/password"

    responses = [
        upload(client),
        upload(client, path="/api/files/report", method="PUT"),
        client.put(url, json={"password": PASSWORD}),
        client.delete(url),
    ]
    for response in responses:
        assert (response.status_code, response.json()) == (400, {"detail": OPEN})
    assert files(settings) == ["report.locked"]


def test_busy_hashing_stores_nothing(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(password: str) -> str:
        raise passwords.PasswordBusy("busy")

    monkeypatch.setattr(passwords, "hash_password", busy)
    response = upload(client)

    assert response.status_code == 503
    assert "retry-after" in response.headers
    assert files(settings) == []


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("application/x-www-form-urlencoded", b"password=correct+horse"),
        ("application/x-www-form-urlencoded", b"html=%3Cp%3E&Password=correct+horse"),
        ("application/json; charset=utf-8", b'{"html": "<p>", "password": "x"}'),
        # curl --data-binary @page.html -d "password=...", and the reverse order
        (
            "application/x-www-form-urlencoded",
            b"<html><p>x</p></html>&password=hunter2222",
        ),
        ("application/x-www-form-urlencoded", b"<p>x</p>\n&PassWord=hunter2222"),
        ("application/x-www-form-urlencoded", b"password=hunter2222&<html></html>"),
        # the appended password may hold "<" or ">", or follow another field
        ("application/x-www-form-urlencoded", b"<html></html>&password=ab>cdefgh"),
        ("application/x-www-form-urlencoded", b"<html></html>\n&password=ab<cd>efgh"),
        (
            "application/x-www-form-urlencoded",
            b"<html></html>&slug=x&Password=hunter2222",
        ),
        ("application/x-www-form-urlencoded", b"<h1>hi&password=ab>cdefgh"),
        # curl -d '{...}' without a JSON content type
        ("application/x-www-form-urlencoded", b'{"html": "<p>", "password": "x"}'),
        ("text/plain", b'\xef\xbb\xbf {"html": "<p>", "Password": "x"}'),
        ("application/x-www-form-urlencoded", b'{"a": 1}&password=hunter2222'),
    ],
)
@pytest.mark.parametrize(
    ("method", "path"), [("POST", "/api/upload"), ("PUT", "/api/files/report")]
)
def test_password_in_a_raw_body_is_rejected(
    client: TestClient,
    settings: Settings,
    method: str,
    path: str,
    content_type: str,
    body: bytes,
) -> None:
    response = client.request(
        method, path, content=body, headers=AUTH | {"Content-Type": content_type}
    )

    assert response.status_code == 400
    assert "multipart field 'password'" in response.json()["detail"]
    assert files(settings) == []


@pytest.mark.parametrize(
    "html",
    [
        b'\n<a href="?a=1&password=x">link</a>',
        b"<p>Call ?a=1&password=x to test</p>",
        b'<p>hi</p><img src="?a=1&password=x">',
        b'<a href="?a=1&password=x">link</a>\n',
        b'<a href="?a=1&password=x">link</a>\n<!-- &password=x -->\n',
    ],
)
def test_html_sent_with_a_form_content_type_is_still_published(
    client: TestClient, html: bytes
) -> None:
    """curl --data-binary labels a file this way."""
    headers = AUTH | {"Content-Type": "application/x-www-form-urlencoded"}

    response = client.put("/api/files/report", content=html, headers=headers)

    assert response.status_code == 200
    assert client.get("/report").content == html
