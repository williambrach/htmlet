"""Locked pages: the unlock form, the cookie that opens them and attempt limits."""

from __future__ import annotations

import asyncio
import threading
import weakref

import anyio.to_thread
import httpx2
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from httpx2 import Response
from starlette.types import Message

from app import config, passwords, storage
from app.config import Settings
from app.main import app, password_errors
from app.security import SESSION_COOKIE
from app.unlock import UNLOCK_COOKIE

from .conftest import API_KEY, AUTH

PASSWORD = "correct horse é"
HTML = b"<h1>top secret"


@pytest.fixture(scope="module")
def hashed() -> str:
    return passwords.hash_password(PASSWORD)


@pytest.fixture
def locked(client: TestClient, hashed: str) -> TestClient:
    for slug in ("report", "other"):
        assert storage.save_new(slug, HTML, hashed)
    return client


@pytest.fixture
def fake_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    """For tests about counting, where scrypt would only cost time."""
    monkeypatch.setattr(passwords, "verify_password", lambda p, _: p == PASSWORD)


def unlock(
    client: TestClient, slug: str = "report", password: str = PASSWORD
) -> Response:
    return client.post(
        f"/api/unlock/{slug}", data={"password": password}, follow_redirects=False
    )


def assert_form(response: Response, status: int = 401) -> None:
    assert response.status_code == status
    assert "Password required" in response.text
    assert "top secret" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/report", "/report.html"])
def test_locked_page_hides_its_content(locked: TestClient, path: str) -> None:
    assert_form(locked.get(path))


def test_locked_html_address_moves_to_the_cookie_path(locked: TestClient) -> None:
    response = locked.get("/report.html", follow_redirects=False)

    assert response.status_code == 307
    assert response.headers["location"] == "/report"
    assert response.headers["cache-control"] == "no-store"


# /report?tab=2&x="<b> as sent raw, and as it may appear in a header or the form
QUERY = 'tab=2&x="<b>'
SAFE_QUERY = "tab=2&x=%22%3Cb%3E"


def raw_request(method: str, path: str, query: bytes, body: bytes = b"") -> Response:
    """Send query bytes as they are; the test client would encode them first."""
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("203.0.113.7", 1234),
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
    }
    asyncio.run(app(scope, receive, send))
    return Response(sent[0]["status"], headers=sent[0]["headers"])


def test_unlocking_keeps_the_query(locked: TestClient) -> None:
    action = 'action="/api/unlock/report?tab=2&amp;x=%22%3Cb%3E"'

    moved = locked.get(f"/report.html?{QUERY}", follow_redirects=False)
    assert moved.headers["location"] == f"/report?{SAFE_QUERY}"
    assert action in locked.get(f"/report?{QUERY}").text
    wrong = unlock(locked, f"report?{SAFE_QUERY}", "wrong password")
    assert action in wrong.text
    right = unlock(locked, f"report?{SAFE_QUERY}")
    assert right.headers["location"] == f"/report?{SAFE_QUERY}"
    assert locked.get(right.headers["location"]).content == HTML

    storage.set_password("report", None)
    public = unlock(locked, f"report?{SAFE_QUERY}")
    assert public.headers["location"] == f"/report?{SAFE_QUERY}"


def test_a_hostile_query_stays_in_the_address(client: TestClient) -> None:
    storage.save_new("report", b"<p>public")

    response = raw_request(
        "POST", "/api/unlock/report", b"a=\r\nSet-Cookie: x=1#//evil.example/\"'<"
    )

    assert response.status_code == 303
    assert response.headers["location"] == (
        "/report?a=%0D%0ASet-Cookie:%20x=1%23//evil.example/%22'%3C"
    )
    assert "set-cookie" not in response.headers


def test_right_password_opens_the_page(locked: TestClient) -> None:
    response = unlock(locked)

    assert response.status_code == 303
    assert response.headers["location"] == "/report"
    assert response.headers["cache-control"] == "no-store"
    assert "Path=/report;" in response.headers["set-cookie"] + ";"
    assert locked.get("/report").content == HTML
    assert locked.get("/report.html").content == HTML


def test_wrong_password_gets_the_form_again(locked: TestClient) -> None:
    response = unlock(locked, password="wrong password")

    assert_form(response)
    assert "That password didn&#x27;t match." in response.text
    assert "set-cookie" not in response.headers


def test_unlocked_page_is_not_cached(locked: TestClient) -> None:
    unlock(locked)
    response = locked.get("/report")

    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-security-policy"] == config.DEFAULT_CSP
    assert response.headers["x-content-type-options"] == "nosniff"


def test_cookie_opens_only_its_page(locked: TestClient) -> None:
    unlock(locked)
    token = locked.cookies[UNLOCK_COOKIE]
    locked.cookies.clear()

    cookie = {"Cookie": f"{UNLOCK_COOKIE}={token}"}
    assert locked.get("/report", headers=cookie).status_code == 200
    assert_form(locked.get("/other", headers=cookie))


def test_changed_password_ends_old_access(locked: TestClient) -> None:
    unlock(locked)
    storage.set_password("report", passwords.hash_password("another password"))

    assert_form(locked.get("/report"))


def test_password_changed_while_checking_gets_no_access(
    locked: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed = "scrypt$16384$8$1$" + "B" * 22 + "$" + "A" * 43

    def verify(password: str, stored: str) -> bool:
        storage.set_password("report", changed)
        return True

    monkeypatch.setattr(passwords, "verify_password", verify)
    assert unlock(locked).status_code == 303
    assert_form(locked.get("/report"))


def test_api_key_header_opens_a_locked_page(locked: TestClient) -> None:
    for headers in (AUTH, {"Authorization": f"Bearer {API_KEY}"}):
        for path in ("/report", "/report.html"):
            response = locked.get(path, headers=headers, follow_redirects=False)
            assert response.content == HTML
            assert response.headers["cache-control"] == "private, no-store"

    assert_form(locked.get("/report", headers={"X-API-Key": "wrong" * 8}))
    assert locked.post("/api/login", headers=AUTH).status_code == 200
    assert SESSION_COOKIE in locked.cookies
    assert_form(locked.get("/report", headers={"X-HS-Auth": "1"}))


def test_anonymous_mode_does_not_open_locked_pages(
    locked: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "allow_anonymous", True)
    monkeypatch.setattr(settings, "api_keys", set())

    assert_form(locked.get("/report", headers=AUTH))


def test_damaged_page_stays_locked(client: TestClient, settings: Settings) -> None:
    (settings.data_dir / "report.locked").write_bytes(b"<h1>top secret")

    assert_form(client.get("/report"))
    assert_form(unlock(client))


def test_eleventh_attempt_waits(locked: TestClient, fake_verify: None) -> None:
    for _ in range(10):
        assert unlock(locked, password="wrong password").status_code == 401
    response = unlock(locked)

    assert_form(response, 429)
    wait = int(response.headers["retry-after"])
    assert 1 <= wait <= 60
    assert f"Too many attempts. Try again in {wait} seconds." in response.text
    assert "set-cookie" not in response.headers


def test_success_does_not_reset_other_attempts(
    locked: TestClient, fake_verify: None
) -> None:
    for _ in range(9):
        unlock(locked, "other", "wrong password")
    assert unlock(locked).status_code == 303
    assert unlock(locked, "other", "wrong password").status_code == 401
    assert unlock(locked, "other").status_code == 429


def test_unlock_body_is_capped(locked: TestClient) -> None:
    response = locked.post("/api/unlock/report", content=b"x" * 70_000)

    assert response.status_code == 413
    assert "payload too large" in response.json()["detail"]


def test_busy_hashing_is_503(
    locked: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(password: str, stored: str) -> bool:
        raise passwords.PasswordBusy("busy")

    monkeypatch.setattr(passwords, "verify_password", busy)
    for _ in range(11):  # a busy server costs no attempts
        response = unlock(locked)
        assert_form(response, 503)
    assert "The server is busy. Try again in a moment." in response.text


def test_unlock_edge_cases(client: TestClient, hashed: str) -> None:
    storage.save_new("page", b"<p>public")
    storage.save_new("report", HTML, hashed)

    public = unlock(client, "page")
    assert (public.status_code, public.headers["location"]) == (303, "/page")
    assert "set-cookie" not in public.headers
    assert unlock(client, "missing").status_code == 404
    assert unlock(client, "bad.slug").status_code == 404
    assert_form(client.post("/api/unlock/report", data={"other": "x"}))
    assert_form(client.post("/api/unlock/report", content=b"password=\xff\xfe"))


def test_password_errors_become_api_errors() -> None:
    with pytest.raises(HTTPException) as invalid, password_errors():
        passwords.clean_password("short")
    with pytest.raises(HTTPException) as busy, password_errors():
        raise passwords.PasswordBusy("busy")

    assert invalid.value.status_code == 400
    assert invalid.value.detail == "password must be 8 to 256 characters"
    assert busy.value.status_code == 503
    assert "Retry-After" in (busy.value.headers or {})


def test_password_checks_use_their_own_threads(
    settings: Settings, hashed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow checks queue on the event loop, leaving the shared threads to pages."""
    release = threading.Event()
    running: list[str] = []

    def verify(password: str, stored: str) -> bool:
        running.append(password)
        release.wait(timeout=10)
        return False

    monkeypatch.setattr(passwords, "verify_password", verify)
    storage.save_new("report", HTML, hashed)
    storage.save_new("page", b"<p>public")

    async def scenario() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            unlocks = [
                asyncio.create_task(
                    client.post("/api/unlock/report", data={"password": str(n)})
                )
                for n in range(6)
            ]
            try:
                async with asyncio.timeout(5):
                    while len(running) < 4:
                        await asyncio.sleep(0.01)
                    response = await client.get("/page")
                assert response.content == b"<p>public"
                assert len(running) == 4
            finally:
                release.set()
                await asyncio.gather(*unlocks)

    asyncio.run(scenario())


def test_password_check_does_not_hold_the_page(
    locked: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anyone can queue checks, so each must not keep the HTML in memory."""
    read_page = storage.read_page
    pages: list[weakref.ref[storage.StoredPage]] = []
    held: list[bool] = []

    def read(slug: str) -> storage.StoredPage | None:
        page = read_page(slug)
        assert page is not None
        pages.append(weakref.ref(page))
        return page

    def verify(password: str, stored: str) -> bool:
        held.append(pages[-1]() is not None)
        return True

    monkeypatch.setattr(storage, "read_page", read)
    monkeypatch.setattr(passwords, "verify_password", verify)

    assert unlock(locked).status_code == 303
    assert held == [False]
