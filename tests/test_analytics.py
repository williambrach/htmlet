"""Counting page opens: what is counted, what is kept, and who can read it."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError

from app import analytics, passwords, storage
from app.config import Settings
from app.main import app
from client.htmlet import main as cli

from .conftest import API_KEY, AUTH, BASE_URL, READ_AUTH
from .test_mcp import call

TODAY = date(2027, 1, 31)
CHROME = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36"
)
IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1"
)
PASSWORD = "correct horse"


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
    set_day(monkeypatch, TODAY)


def set_day(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    monkeypatch.setattr(analytics, "_today", lambda: day)


@pytest.fixture
def page(client: TestClient) -> Iterator[TestClient]:
    """A client for an instance with one page, "page"."""
    storage.save_overwrite("page", b"<h1>hi")
    yield client


def open_page(
    client: TestClient, path: str = "/page", agent: str = CHROME, **headers: str
) -> None:
    named = {name.replace("_", "-"): value for name, value in headers.items()}
    response = client.get(path, headers={"User-Agent": agent} | named)
    assert response.status_code == 200


def stats(client: TestClient, slug: str = "page", days: int = 30) -> dict[str, Any]:
    response = client.get(f"/api/files/{slug}/stats?days={days}", headers=AUTH)
    assert response.status_code == 200
    return response.json()


def from_address(host: str) -> TestClient:
    """A client with another IP address. The app is already running."""
    return TestClient(app, client=(host, 50000))


# --- what is counted ------------------------------------------------------ #
def test_opens_and_visitors(page: TestClient) -> None:
    open_page(page)
    open_page(page)
    open_page(page, path="/page.html", agent=IPHONE)

    found = stats(page)
    assert (found["opens"], found["visitors"], found["total_opens"]) == (3, 2, 3)
    assert found["last_opened"] == "2027-01-31"
    assert found["url"] == f"{BASE_URL}/page"
    assert found["daily"][-1] == {"day": "2027-01-31", "opens": 3, "visitors": 2}
    assert len(found["daily"]) == 30
    assert found["devices"] == [
        {"name": "desktop", "opens": 2},
        {"name": "mobile", "opens": 1},
    ]


def test_visitors_by_shortened_address(page: TestClient) -> None:
    for host in ("203.0.113.7", "203.0.113.99", "::ffff:203.0.113.1"):
        open_page(from_address(host))  # one network
    open_page(from_address("203.0.114.7"))
    for host in ("2001:db8:1:2::3", "2001:db8:1:ffff::9"):
        open_page(from_address(host))  # one network
    open_page(from_address("2001:db8:2::3"))

    found = stats(page)
    assert (found["opens"], found["visitors"]) == (7, 4)


@pytest.mark.parametrize(
    "headers",
    [
        {"User-Agent": ""},
        {"User-Agent": "curl/8.9.1"},
        {"User-Agent": "WhatsApp/2.24.1 A"},
        {"User-Agent": "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)"},
        {
            "User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discord.com)"
        },
        {"User-Agent": f"{CHROME} facebookexternalhit/1.1 Twitterbot/1.0"},
        {"User-Agent": CHROME.replace("Chrome/", "HeadlessChrome/")},
        {"User-Agent": CHROME, "Sec-Purpose": "prefetch;prerender"},
        {"User-Agent": CHROME, "Purpose": "prefetch"},
        {"User-Agent": CHROME, "Sec-Fetch-Dest": "empty"},
        {"User-Agent": CHROME, "Sec-Fetch-Dest": "image"},
        {"User-Agent": CHROME} | AUTH,
    ],
)
def test_not_an_open(page: TestClient, headers: dict[str, str]) -> None:
    assert page.get("/page", headers=headers).status_code == 200
    assert stats(page)["total_opens"] == 0


@pytest.mark.parametrize("destination", ["document", "iframe"])
def test_page_loads_are_counted(page: TestClient, destination: str) -> None:
    open_page(page, Sec_Fetch_Dest=destination)
    open_page(page, agent=CHROME.replace("Linux x86_64", "Android 10; CUBOT X30"))
    assert stats(page)["total_opens"] == 2


def test_own_opens_are_not_counted(page: TestClient) -> None:
    page.post("/api/login", json={"key": API_KEY})
    open_page(page)
    assert stats(page)["total_opens"] == 0

    page.post("/api/logout")
    open_page(page)
    assert stats(page)["total_opens"] == 1


def test_missing_page_is_not_counted(page: TestClient) -> None:
    assert page.get("/missing", headers={"User-Agent": CHROME}).status_code == 404
    with sqlite3.connect(storage.settings.data_dir / "analytics.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM counts").fetchone() == (0,)


def test_head_is_not_an_open(page: TestClient) -> None:
    assert page.head("/page", headers={"User-Agent": CHROME}).status_code == 200
    assert stats(page)["total_opens"] == 0


@pytest.mark.parametrize("cookie", [b"\xe9.def", b"abc.\xe9", b"abc", b""])
def test_a_malformed_session_cookie_is_a_visitor(
    page: TestClient, cookie: bytes
) -> None:
    headers = {b"User-Agent": CHROME.encode(), b"Cookie": b"hs_session=" + cookie}
    assert page.get("/page", headers=headers).status_code == 200
    assert stats(page)["visitors"] == 1


def test_locked_page_counts_once_it_opens(client: TestClient) -> None:
    storage.save_overwrite("page", b"<h1>hi", passwords.hash_password(PASSWORD))
    agent = {"User-Agent": CHROME}

    assert client.get("/page", headers=agent).status_code == 401
    client.post("/api/unlock/page", data={"password": "wrong one"}, headers=agent)
    assert stats(client)["total_opens"] == 0

    # Follows the redirect to the page.
    unlocked = client.post(
        "/api/unlock/page", data={"password": PASSWORD}, headers=agent
    )
    assert unlocked.status_code == 200
    assert stats(client)["total_opens"] == 1


# --- where visitors come from --------------------------------------------- #
@pytest.mark.parametrize(
    ("referrer", "host"),
    [
        ("https://www.News.example:8443/private/path?id=7#x", "news.example"),
        ("https://user:secret@news.example/", "news.example"),
        ("android-app://com.slack/", "com.slack"),
        ("", None),
        ("about:blank", None),
        ("https://[broken/", None),
        ("http://203.0.113.7:8080/", None),
        ("http://[2001:db8::1]/", None),
        ("https://<script>/", None),
        ("https://" + "a" * 300 + "/", None),
    ],
)
def test_referrer_is_only_a_host(
    page: TestClient, referrer: str, host: str | None
) -> None:
    open_page(page, Referer=referrer)
    expected = [{"name": host, "opens": 1}] if host else []
    assert stats(page)["referrers"] == expected
    assert stats(page)["total_opens"] == 1


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("Newsletter", "newsletter"),
        ("jar%20%C4%8D", "jar č"),
        ("jane@example.com", None),
        ("%1b[31mred", None),
        ("x" * 61, None),
        ("", None),
    ],
)
def test_utm_source(
    page: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    sent: str,
    kept: str | None,
) -> None:
    monkeypatch.setattr(settings, "analytics_utm", False)
    open_page(page, path=f"/page?utm_source={sent}")
    assert stats(page)["utm_sources"] == []

    monkeypatch.setattr(settings, "analytics_utm", True)
    open_page(page, path=f"/page?utm_source={sent}")
    assert stats(page)["utm_sources"] == ([{"name": kept, "opens": 1}] if kept else [])


@pytest.mark.parametrize(("counted", "flag"), [(True, "on"), (False, "off")])
def test_web_ui_knows_whether_utm_source_counts(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    settings: Settings,
    counted: bool,
    flag: str,
) -> None:
    monkeypatch.setattr(settings, "analytics_utm", counted)
    html = client.get("/").text
    assert f'<body data-utm="{flag}">' in html
    assert "{{" not in html


@pytest.mark.parametrize(
    ("value", "on"),
    [(None, True), ("", True), ("true", True), ("false", False), ("0", False)],
)
@pytest.mark.parametrize("name", ["ANALYTICS", "ANALYTICS_UTM"])
def test_switches_are_on_by_default(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str | None, on: bool
) -> None:
    """Compose passes an unset variable on as an empty one."""
    monkeypatch.delenv(name, raising=False)
    if value is not None:
        monkeypatch.setenv(name, value)
    assert getattr(Settings(), name.lower()) is on


def test_made_up_referrers_do_not_fill_the_disk(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(analytics, "MAX_VALUES", 2)
    for name in ("a", "b", "c", "d", "a"):
        open_page(page, Referer=f"https://{name}.example/")
    assert stats(page)["referrers"] == [
        {"name": "a.example", "opens": 2},
        {"name": "other", "opens": 2},
        {"name": "b.example", "opens": 1},
    ]


def test_made_up_names_are_limited_across_pages(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.save_overwrite("second", b"x")
    monkeypatch.setattr(analytics, "MAX_NEW_NAMES", 2)
    for path, name in (
        ("/page", "a"),
        ("/page", "b"),
        ("/second", "c"),
        ("/page", "a"),
    ):
        open_page(page, path=path, Referer=f"https://{name}.example/")
    assert stats(page, "second")["referrers"] == [{"name": "other", "opens": 1}]
    assert stats(page)["referrers"][0] == {"name": "a.example", "opens": 2}


def test_one_page_cannot_use_up_the_visitors(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage.save_overwrite("second", b"x")
    monkeypatch.setattr(analytics, "MAX_PAGE_VISITORS", 2)
    for version in range(5):
        open_page(page, agent=f"{CHROME} v{version}")
    open_page(page, path="/second")
    assert (stats(page)["opens"], stats(page)["visitors"]) == (5, 2)
    assert stats(page, "second")["visitors"] == 1


def test_only_the_start_of_a_user_agent_is_read(page: TestClient) -> None:
    start = CHROME.ljust(analytics.MAX_AGENT)
    open_page(page, agent=f"{start} one")
    open_page(page, agent=f"{start} two Googlebot")
    assert (stats(page)["opens"], stats(page)["visitors"]) == (2, 1)


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        (CHROME, ("desktop", "Chrome", "Linux")),
        (IPHONE, ("mobile", "Safari", "iOS")),
        (f"{CHROME} Edg/140.0", ("desktop", "Edge", "Linux")),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) Gecko/20100101 Firefox/140.0",
            ("desktop", "Firefox", "Windows"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/140.0 Mobile Safari/537.36",
            ("mobile", "Chrome", "Android"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 15; SM-X910) AppleWebKit/537.36 Chrome/140.0 Safari/537.36",
            ("tablet", "Chrome", "Android"),
        ),
        ("Mozilla/5.0 (Unheard of)", ("other", "other", "other")),
    ],
)
def test_device_browser_and_system(
    page: TestClient, agent: str, expected: tuple[str, str, str]
) -> None:
    open_page(page, agent=agent)
    found = stats(page)
    names = tuple(found[kind][0]["name"] for kind in ("devices", "browsers", "systems"))
    assert names == expected


# --- privacy -------------------------------------------------------------- #
@pytest.mark.parametrize("header", ["Sec_GPC", "DNT"])
def test_an_objection_leaves_only_the_open(page: TestClient, header: str) -> None:
    open_page(page, Referer="https://news.example/", **{header: "1"})
    found = stats(page)
    assert (found["opens"], found["visitors"]) == (1, 0)
    assert found["referrers"] == found["devices"] == found["browsers"] == []


def test_nothing_about_the_visitor_is_on_disk(page: TestClient, tmp_path: Path) -> None:
    visitor = from_address("203.0.113.7")
    open_page(visitor, Referer="https://news.example/private?id=7")
    for path in tmp_path.iterdir():
        raw = path.read_bytes()
        for secret in (b"203.0", b"Mozilla", b"Chrome/", b"private"):
            assert secret not in raw


def test_visitors_are_forgotten_the_next_day(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_page(page)
    first_key = analytics._today_only._key
    set_day(monkeypatch, TODAY + timedelta(days=1))
    open_page(page)

    assert analytics._today_only._key != first_key
    assert [day["visitors"] for day in stats(page)["daily"][-2:]] == [1, 1]
    assert sum(map(len, analytics._today_only._seen.values())) == 1


def test_old_days_are_deleted(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_page(page)
    last_kept = TODAY + timedelta(days=analytics.KEEP_DAYS - 1)
    for day, opens in ((last_kept, 2), (last_kept + timedelta(days=1), 2)):
        set_day(monkeypatch, day)
        open_page(page)
        assert stats(page)["total_opens"] == opens


# --- pages come and go ---------------------------------------------------- #
def test_replacing_keeps_the_counts_and_deleting_drops_them(page: TestClient) -> None:
    open_page(page)
    page.put("/api/files/page", headers=AUTH, content=b"<h1>new")
    assert stats(page)["total_opens"] == 1

    page.delete("/api/files/page", headers=AUTH)
    page.put("/api/files/page", headers=AUTH, content=b"<h1>another")
    assert stats(page)["total_opens"] == 0
    open_page(page)
    assert stats(page)["visitors"] == 1  # the same browser, but a new page


def test_page_deleted_while_it_is_counted(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    add = analytics._add

    def delete_first(*args: Any) -> None:  # noqa: ANN401
        storage.delete("page")
        analytics.delete("page")
        add(*args)

    monkeypatch.setattr(analytics, "_add", delete_first)
    open_page(page)
    assert analytics.totals(["page"]) == {}


def test_a_broken_database_does_not_break_the_page(
    page: TestClient, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    (settings.data_dir / "analytics.sqlite3").write_bytes(b"not a database" * 100)
    open_page(page)
    assert "could not count an open of page" in caplog.text


BROKEN = b"not a database" * 100


def test_a_broken_database_does_not_break_the_server(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    (settings.data_dir / "analytics.sqlite3").write_bytes(BROKEN)
    with TestClient(app) as client:
        client.put("/api/files/page", headers=AUTH, content=b"<h1>hi")
        open_page(client)
        [file] = client.get("/api/files", headers=AUTH).json()["files"]
        assert (file["slug"], file["opens"]) == ("page", None)
        assert client.delete("/api/files/page", headers=AUTH).status_code == 200
    assert "analytics" in caplog.text


def test_a_locked_database_does_not_hold_up_pages(
    page: TestClient, settings: Settings
) -> None:
    other = sqlite3.connect(settings.data_dir / "analytics.sqlite3")
    other.execute("BEGIN EXCLUSIVE")
    started = time.perf_counter()
    with ThreadPoolExecutor(20) as pool:
        for done in [pool.submit(open_page, page) for _ in range(20)]:
            done.result()
    took = time.perf_counter() - started
    other.close()
    assert took < 3
    assert stats(page)["total_opens"] == 0


def test_a_visitor_whose_open_was_lost_counts_the_next_time(
    page: TestClient, settings: Settings
) -> None:
    open_page(page)
    other = sqlite3.connect(settings.data_dir / "analytics.sqlite3")
    other.execute("BEGIN EXCLUSIVE")
    open_page(page)  # seen before: stays seen
    open_page(page, agent=IPHONE)
    other.close()
    open_page(page)
    open_page(page, agent=IPHONE)
    assert (stats(page)["opens"], stats(page)["visitors"]) == (3, 2)


def test_stats_that_cannot_be_read(
    page: TestClient, server: str, settings: Settings
) -> None:
    (settings.data_dir / "analytics.sqlite3").write_bytes(BROKEN)
    response = page.get("/api/files/page/stats", headers=AUTH)
    assert response.status_code == 503
    assert "can't be read" in response.json()["detail"]
    with pytest.raises(ToolError, match="can't be read"):
        call(server, "get_page_stats", slug="page")


def test_counts_without_a_page_are_deleted_at_startup(page: TestClient) -> None:
    open_page(page)
    storage.delete("page")  # as if deleting its counts had failed
    analytics.initialize()
    assert analytics.totals(["page"]) == {}


def test_old_days_are_deleted_at_startup(
    page: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_page(page)
    set_day(monkeypatch, TODAY + timedelta(days=analytics.KEEP_DAYS))
    analytics.initialize()
    assert analytics.totals(["page"]) == {}


def test_simultaneous_opens_all_count(page: TestClient) -> None:
    with ThreadPoolExecutor(16) as pool:
        for done in [pool.submit(open_page, page) for _ in range(200)]:
            done.result()
    found = stats(page)
    assert (found["opens"], found["visitors"]) == (200, 1)


# --- reading the stats ---------------------------------------------------- #
def test_stats_need_a_key(page: TestClient) -> None:
    for headers in ({}, READ_AUTH):
        assert page.get("/api/files/page/stats", headers=headers).status_code == 401


def test_stats_errors(page: TestClient) -> None:
    def status(path: str) -> int:
        return page.get(f"/api/files/{path}", headers=AUTH).status_code

    assert status("missing/stats") == 404
    assert status("-bad/stats") == 400
    assert status("page/stats?days=0") == 422
    assert status(f"page/stats?days={analytics.KEEP_DAYS + 1}") == 422


def test_period(page: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    open_page(page)
    set_day(monkeypatch, TODAY + timedelta(days=7))
    found = stats(page, days=7)
    assert (found["opens"], found["total_opens"]) == (0, 1)
    assert found["daily"][0]["day"] == "2027-02-01"
    assert stats(page, days=8)["opens"] == 1


def test_list_shows_opens(page: TestClient) -> None:
    storage.save_overwrite("unread", b"x")
    open_page(page)
    files = page.get("/api/files", headers=AUTH).json()["files"]
    assert {file["slug"]: (file["opens"], file["last_opened"]) for file in files} == {
        "page": (1, "2027-01-31"),
        "unread": (0, None),
    }


def test_switched_off(
    page: TestClient, monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    open_page(page)
    monkeypatch.setattr(settings, "analytics", False)
    open_page(page)
    [file] = page.get("/api/files", headers=AUTH).json()["files"]
    assert (file["opens"], file["last_opened"]) == (None, None)
    off = page.get("/api/files/page/stats", headers=AUTH)
    assert off.status_code == 404 and "switched off" in off.json()["detail"]

    monkeypatch.setattr(settings, "analytics", True)
    assert stats(page)["total_opens"] == 1


def test_mcp_and_cli_agree_with_the_api(
    server: str, capsys: pytest.CaptureFixture[str]
) -> None:
    storage.save_overwrite("page", b"<h1>hi")
    headers = {"User-Agent": CHROME, "Referer": "https://news.example/a"}
    httpx2.get(f"{server}/page", headers=headers)

    from_api = httpx2.get(f"{server}/api/files/page/stats", headers=AUTH).json()
    assert from_api["opens"] == 1
    assert call(server, "get_page_stats", slug="page") == from_api
    assert call(server, "list_pages")["files"][0]["opens"] == 1

    cli(["--server", server, "--key", API_KEY, "stats", "page"])
    shown = capsys.readouterr().out
    assert "last 30 days: 1 opens, 1 visitors" in shown
    assert "news.example" in shown
    cli(["--server", server, "--key", API_KEY, "list"])
    assert "1 opens" in capsys.readouterr().out
