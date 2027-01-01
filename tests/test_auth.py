"""API keys, browser sessions, and the fail-closed startup checks."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import app
from app.security import SESSION_COOKIE, make_session_token

from .conftest import API_KEY, AUTH

CSRF = {"X-HS-Auth": "1"}
ENV_EXAMPLE = Path(__file__).parent.parent / ".env.example"
ENV_EXAMPLE_KEY = next(
    line.removeprefix("API_KEYS=")
    for line in ENV_EXAMPLE.read_text().splitlines()
    if line.startswith("API_KEYS=")
)


# --- API keys ------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/upload"),
        ("PUT", "/api/files/page"),
        ("GET", "/api/files"),
        ("DELETE", "/api/files/page"),
    ],
)
@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}])
def test_file_routes_need_a_valid_key(
    client: TestClient, method: str, path: str, headers: dict[str, str]
) -> None:
    response = client.request(method, path, headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "authentication required"}


@pytest.mark.parametrize("headers", [AUTH, {"Authorization": f"Bearer {API_KEY}"}])
def test_key_is_accepted_in_either_header(
    client: TestClient, headers: dict[str, str]
) -> None:
    assert client.get("/api/files", headers=headers).status_code == 200


def test_non_ascii_key_is_unauthorized(client: TestClient) -> None:
    header = client.get("/api/files", headers={b"X-API-Key": "é".encode("latin-1")})
    login = client.post("/api/login", json={"key": "é"})

    assert header.status_code == login.status_code == 401


# --- login and sessions --------------------------------------------------- #
def test_login_accepts_json_form_multipart_or_header(client: TestClient) -> None:
    responses = [
        client.post("/api/login", json={"key": API_KEY}),
        client.post("/api/login", data={"key": API_KEY}),
        client.post("/api/login", files={"key": (None, API_KEY)}),
        client.post("/api/login", headers=AUTH),
    ]
    assert [r.status_code for r in responses] == [200, 200, 200, 200]
    for response in responses:
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{SESSION_COOKIE}=")
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie


def test_login_rejects_bad_credentials(client: TestClient) -> None:
    json_type = {"Content-Type": "application/json"}
    responses = [
        client.post("/api/login"),
        client.post("/api/login", json={"key": "wrong"}),
        client.post("/api/login", json=["not", "an", "object"]),
        client.post("/api/login", content=b"{", headers=json_type),
    ]
    assert [r.status_code for r in responses] == [401, 401, 401, 401]
    assert SESSION_COOKIE not in client.cookies


def test_login_body_is_capped(client: TestClient) -> None:
    assert client.post("/api/login", json={"key": "x" * 70_000}).status_code == 413


def test_session_cookie_needs_the_csrf_header(client: TestClient) -> None:
    assert client.get("/api/session").json()["authenticated"] is False
    client.post("/api/login", json={"key": API_KEY})

    assert client.get("/api/session").json()["authenticated"] is True
    assert client.get("/api/files").status_code == 401
    assert client.get("/api/files", headers=CSRF).status_code == 200

    client.post("/api/logout")
    assert client.get("/api/session").json()["authenticated"] is False
    assert client.get("/api/files", headers=CSRF).status_code == 401


def test_expired_and_tampered_sessions_are_rejected(
    client: TestClient, settings: Settings
) -> None:
    now = time.time()
    expired = make_session_token(now - settings.session_max_age - 60)
    payload = make_session_token(now).split(".")[0]
    signature = expired.split(".")[1]

    for token in (expired, f"{payload}.{signature}", "garbage"):
        cookie = {"Cookie": f"{SESSION_COOKIE}={token}"}
        assert client.get("/api/files", headers=CSRF | cookie).status_code == 401


# --- configuration -------------------------------------------------------- #
def test_anonymous_mode_allows_uploads(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "api_keys", set())
    monkeypatch.setattr(settings, "allow_anonymous", True)

    assert client.post("/api/upload", content=b"x").status_code == 201
    assert client.get("/api/session").json() == {
        "authenticated": True,
        "anonymous": True,
    }


@pytest.mark.parametrize(
    ("api_keys", "message"),
    [
        (set(), "no upload auth configured"),
        ({"change-me-please"}, "weak or placeholder"),
        ({ENV_EXAMPLE_KEY}, "weak or placeholder"),
        ({"short"}, "weak or placeholder"),
        ({API_KEY, "short"}, "weak or placeholder"),
    ],
)
def test_startup_refuses_missing_or_weak_keys(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    api_keys: set[str],
    message: str,
) -> None:
    monkeypatch.setattr(settings, "api_keys", api_keys)
    with pytest.raises(RuntimeError, match=message), TestClient(app):
        pass
