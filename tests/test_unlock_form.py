"""The unlock form, its cookie and the client key used to limit attempts."""

from __future__ import annotations

import os
import re

import pytest
from fastapi import Request, Response

from app import unlock
from app.config import Settings

STORED = "scrypt$16384$8$1$" + "A" * 22 + "$" + "A" * 43


@pytest.fixture(autouse=True)
def fake_passwords(monkeypatch: pytest.MonkeyPatch) -> None:
    """Swap the token functions for fakes unless SUPERLITE_REAL=1."""
    if os.environ.get("SUPERLITE_REAL") == "1":
        return

    def make(slug: str, stored: str, now: float) -> str:
        return f"{slug}|{stored}"

    def valid(token: str, slug: str, stored: str, now: float) -> bool:
        return token == f"{slug}|{stored}"

    monkeypatch.setattr(unlock.passwords, "make_unlock_token", make)
    monkeypatch.setattr(unlock.passwords, "unlock_token_valid", valid)


def _request(
    host: str | None = "203.0.113.7", scheme: str = "http", cookie: str = ""
) -> Request:
    headers = [(b"cookie", cookie.encode("latin-1"))] if cookie else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/report",
            "query_string": b"",
            "scheme": scheme,
            "server": ("pages.example", 80),
            "headers": headers,
            "client": None if host is None else (host, 1234),
        }
    )


def _body(message: str = "", slug: str = "report") -> str:
    return bytes(unlock.unlock_page(slug, message=message).body).decode()


def test_form_headers() -> None:
    first, second = unlock.unlock_page("report"), unlock.unlock_page("report")
    assert first.status_code == 401
    assert first.headers["cache-control"] == "no-store"
    assert first.headers["x-content-type-options"] == "nosniff"
    assert first.headers["referrer-policy"] == "no-referrer"
    assert "retry-after" not in first.headers
    csp = first.headers["content-security-policy"]
    for directive in (
        "default-src 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
    ):
        assert directive in csp
    nonces = [
        re.findall(r"'nonce-([^']+)'", r.headers["content-security-policy"])[0]
        for r in (first, second)
    ]
    assert nonces[0] != nonces[1]
    assert f'<script nonce="{nonces[0]}">' in bytes(first.body).decode()


def test_form_content() -> None:
    body = _body()
    assert 'method="post"' in body
    assert 'action="/api/unlock/report"' in body
    assert 'name="password"' in body
    assert 'autocomplete="current-password"' in body
    assert "autofocus" in body
    assert body.count("<label") == 1
    assert "<strong>report</strong>" in body
    assert 'role="alert"' not in body
    assert "location.hash" in body and "history.replaceState" in body
    # Nothing external.
    assert not re.search(r"(src|href)=|https?://|@import|url\(", body)


def test_a_second_submit_does_not_repeat_the_hash() -> None:
    body = _body()
    # The action is read once, before any submit has changed the attribute.
    assert body.count('getAttribute("action")') == 1
    assert body.index('getAttribute("action")') < body.index("addEventListener")
    assert "form.action = action + location.hash;" in body


def test_the_query_is_kept_and_escaped() -> None:
    response = unlock.unlock_page("report", query="?a=1&b='\"></form><script>")
    body = bytes(response.body).decode()

    assert (
        'action="/api/unlock/report?a=1&amp;b=&#x27;&quot;&gt;&lt;/form&gt;'
        '&lt;script&gt;"'
    ) in body
    assert body.count("<script") == 1
    # The address shown after a wrong password keeps the query too.
    assert "location.search + location.hash" in body


def test_message_is_escaped() -> None:
    body = _body("<b>x")
    assert 'role="alert"' in body
    assert "&lt;b&gt;x" in body and "<b>x" not in body


def test_slug_is_escaped_and_placeholders_are_not_expanded() -> None:
    body = _body(message="{{nonce}}", slug='"><i>{{message}}')
    assert "<i>" not in body
    assert "&quot;&gt;&lt;i&gt;{{message}}" in body
    assert 'role="alert">{{nonce}}<' in body


def test_retry_after_header() -> None:
    response = unlock.unlock_page("report", status=429, retry_after=30)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "30"


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_cookie_flags(settings: Settings, scheme: str) -> None:
    response = Response()
    unlock.set_unlock_cookie(response, _request(scheme=scheme), "report", STORED)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("hs_page=")
    assert unlock.UNLOCK_COOKIE == "hs_page"
    flags = [part.strip().lower() for part in cookie.split(";")[1:]]
    assert "httponly" in flags
    assert "samesite=lax" in flags
    assert "path=/report" in flags
    assert f"max-age={settings.session_max_age}" in flags
    assert ("secure" in flags) is (scheme == "https")


def test_the_cookie_unlocks_its_page(settings: Settings) -> None:
    response = Response()
    unlock.set_unlock_cookie(response, _request(), "report", STORED)
    cookie = response.headers["set-cookie"].split(";")[0]
    request = _request(cookie=cookie)
    assert unlock.is_unlocked(request, "report", STORED)
    assert not unlock.is_unlocked(request, "other", STORED)
    assert not unlock.is_unlocked(request, "report", "changed")
    assert not unlock.is_unlocked(_request(), "report", STORED)


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2:3::9", "2001:db8:1:2::/64"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("fe80::1%en0", "fe80::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("testclient", "testclient"),
        (None, "unknown"),
    ],
)
def test_client_key(host: str | None, key: str) -> None:
    assert unlock.client_key(_request(host=host)) == key
