"""The MCP server, driven by a real MCP client against a real server."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from app.config import Settings
from app.main import _MCP_MAX_READ, _mcp_auth, get_page
from app.security import ApiKeyVerifier

from .conftest import API_KEY, AUTH, BASE_URL, LIMIT
from .test_split import RECEIPT, data_of

INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
ACCEPT = {"Accept": "application/json, text/event-stream"}
PASSWORD = "correct horse"


def connect(server: str) -> Client:
    return Client(StreamableHttpTransport(f"{server}/mcp", auth=API_KEY))


def call(server: str, tool: str, **arguments: object) -> Any:  # noqa: ANN401
    """Call one tool and return its structured result."""

    async def _call() -> object:
        async with connect(server) as client:
            result = await client.call_tool(tool, arguments)
            return result.structured_content

    return asyncio.run(_call())


def read_page(server: str, slug: str) -> str:
    """Call get_page, which returns bare text instead of a structured result."""

    async def _read() -> str:
        async with connect(server) as client:
            result = await client.call_tool("get_page", {"slug": slug})
        assert result.structured_content is None  # the HTML is sent only once
        [block] = result.content
        return block.text

    return asyncio.run(_read())


# --- access --------------------------------------------------------------- #
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer é".encode()}],
)
def test_mcp_needs_a_valid_key(server: str, headers: dict) -> None:
    response = httpx2.post(f"{server}/mcp", json=INITIALIZE, headers=ACCEPT | headers)
    assert response.status_code == 401


def test_session_cookie_does_not_open_mcp(server: str) -> None:
    with httpx2.Client(base_url=server, headers=ACCEPT) as browser:
        assert browser.post("/api/login", json={"key": API_KEY}).status_code == 200
        response = browser.post("/mcp", json=INITIALIZE, headers={"X-HS-Auth": "1"})
    assert response.status_code == 401


def test_unknown_hosts_are_rejected(server: str) -> None:
    headers = ACCEPT | {"Authorization": f"Bearer {API_KEY}", "Host": "evil.example"}
    response = httpx2.post(f"{server}/mcp", json=INITIALIZE, headers=headers)
    assert response.status_code == 421


def test_public_hosts_are_accepted(tmp_path: Path) -> None:
    """BASE_URL's host and FASTMCP_HTTP_ALLOWED_HOSTS (see docs/traefik) both work.

    The allowed hosts are fixed when the app is imported, so this needs a fresh
    process with the deployment's environment.
    """
    script = """
from fastapi.testclient import TestClient
from app.main import app

with TestClient(app) as client:
    for host in ("pages.example", "admin.example", "evil.example"):
        print(client.post("/mcp", headers={"Host": host}).status_code)
"""
    env = os.environ | {
        "API_KEYS": API_KEY,
        "DATA_DIR": str(tmp_path),
        "BASE_URL": "https://pages.example",
        "FASTMCP_HTTP_ALLOWED_HOSTS": '["admin.example"]',
    }
    env.pop("FASTAPI_PUBLIC_URL", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    # 401: the host is fine and only the key is missing. 421: unknown host.
    assert result.stdout.split() == ["401", "401", "421"]


def test_only_an_open_instance_runs_without_auth(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(_mcp_auth(), ApiKeyVerifier)
    monkeypatch.setattr(settings, "allow_anonymous", True)
    assert isinstance(_mcp_auth(), ApiKeyVerifier)  # a configured key still counts
    monkeypatch.setattr(settings, "api_keys", set())
    assert _mcp_auth() is None
    monkeypatch.setattr(settings, "allow_anonymous", False)
    assert isinstance(_mcp_auth(), ApiKeyVerifier)


def test_mcp_path_is_not_a_page(client: TestClient) -> None:
    assert client.put("/api/files/mcp", content=b"x", headers=AUTH).status_code == 400


# --- tools ---------------------------------------------------------------- #
def test_tools_are_listed(server: str) -> None:
    async def _list() -> dict[str, bool | None]:
        async with connect(server) as client:
            tools = await client.list_tools()
        return {
            tool.name: tool.annotations.read_only_hint if tool.annotations else None
            for tool in tools
        }

    assert asyncio.run(_list()) == {
        "publish_page": None,
        "publish_split": None,
        "list_pages": True,
        "get_page": True,
        "delete_page": None,
    }


def test_publish_read_update_delete(server: str) -> None:
    html = "<h1>Ahoj, svet – čau</h1>"
    size = len(html.encode())

    auto = call(server, "publish_page", html=html)
    assert auto == {
        "slug": "html-1",
        "url": f"{BASE_URL}/html-1",
        "size": size,
        "protected": False,
    }
    assert httpx2.get(f"{server}/html-1").content == html.encode()

    named = call(server, "publish_page", html="<p>1", slug="report")
    assert named["url"] == f"{BASE_URL}/report"
    call(server, "publish_page", html="<p>2", slug="report", overwrite=True)
    assert read_page(server, "report") == "<p>2"

    listing = call(server, "list_pages")
    assert [page["slug"] for page in listing["files"]] == ["html-1", "report"]

    assert call(server, "delete_page", slug="report") == {"deleted": "report"}
    assert httpx2.get(f"{server}/report").status_code == 404


def test_publish_does_not_overwrite_by_default(server: str) -> None:
    call(server, "publish_page", html="original", slug="report")

    with pytest.raises(ToolError, match="already exists; set overwrite"):
        call(server, "publish_page", html="other", slug="report")
    assert read_page(server, "report") == "original"


def test_get_page_refuses_pages_too_big_for_a_model(
    server: str, settings: Settings
) -> None:
    (settings.data_dir / "fits.html").write_bytes(b"x" * _MCP_MAX_READ)
    (settings.data_dir / "big.html").write_bytes(b"x" * (_MCP_MAX_READ + 1))

    assert _MCP_MAX_READ <= 150_000  # the most claude.ai takes from a tool
    assert len(read_page(server, "fits")) == _MCP_MAX_READ
    with pytest.raises(ToolError, match=f"too large.*{BASE_URL}/big"):
        call(server, "get_page", slug="big")


def test_publish_split_and_save_the_finished_one(
    server: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_upload_bytes", 100_000)
    page = call(server, "publish_split", receipt=RECEIPT)
    slug = page["slug"]
    assert re.fullmatch(r"split-bistro-lipa-[0-9a-f]{10}", slug)
    assert page["url"] == f"{BASE_URL}/{slug}"
    data = data_of(httpx2.get(f"{server}/{slug}").content)
    assert data["people"] == ["Ana", "Ben", "Cleo"] and "state" not in data

    state = f"r={data['rev']}&a=4-0.1-1.1.1-0.0.1&t=500&m=eq"
    link = f"{page['url']}#{state}"
    update = {"receipt": RECEIPT, "slug": slug, "finished_link": link}
    with pytest.raises(ToolError, match="set overwrite"):
        call(server, "publish_split", **update)
    assert call(server, "publish_split", **update, overwrite=True)["slug"] == slug
    assert data_of(httpx2.get(f"{server}/{slug}").content)["state"] == state


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("publish_page", {"html": ""}, "empty upload"),
        ("publish_page", {"html": "x" * (LIMIT + 1)}, "payload too large"),
        ("publish_page", {"html": "č" * (LIMIT // 2 + 1)}, "payload too large"),
        ("publish_page", {"html": "x", "slug": "../x"}, "invalid slug"),
        ("publish_page", {"html": "x", "slug": "api", "overwrite": True}, "invalid"),
        ("publish_page", {"html": "x", "slug": "page\n"}, "invalid slug"),
        ("publish_split", {"receipt": RECEIPT | {"total": 1}}, "add up to 77.99"),
        ("publish_split", {"receipt": RECEIPT | {"people": ["Ana"]}}, "people"),
        ("publish_split", {"receipt": RECEIPT, "finished_link": "x"}, "finished_link"),
        ("publish_split", {"receipt": RECEIPT}, "payload too large"),
        ("get_page", {"slug": "../x"}, "invalid slug"),
        ("get_page", {"slug": "missing"}, "not found"),
        ("delete_page", {"slug": "../x"}, "invalid slug"),
        ("delete_page", {"slug": "missing"}, "not found"),
    ],
)
def test_tool_errors_explain_themselves(
    server: str, settings: Settings, tool: str, arguments: dict, message: str
) -> None:
    with pytest.raises(ToolError, match=message):
        call(server, tool, **arguments)
    assert list(settings.data_dir.iterdir()) == []


def test_file_limit_applies(
    server: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_files", 1)
    call(server, "publish_page", html="x")
    with pytest.raises(ToolError, match="file limit reached"):
        call(server, "publish_page", html="x")


# --- passwords ------------------------------------------------------------ #
def test_publish_with_password(server: str) -> None:
    for slug in (None, "report"):
        reply = call(server, "publish_page", html="<p>1", slug=slug, password=PASSWORD)
        assert reply["protected"] is True
        assert httpx2.get(f"{server}/{reply['slug']}").status_code == 401


def test_overwrite_keeps_the_password(server: str) -> None:
    call(server, "publish_page", html="<p>1", slug="report", password=PASSWORD)

    reply = call(server, "publish_page", html="<p>2", slug="report", overwrite=True)

    assert reply["protected"] is True
    assert httpx2.get(f"{server}/report").status_code == 401
    assert read_page(server, "report") == "<p>2"


def test_split_update_keeps_the_password(
    server: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_upload_bytes", 100_000)
    page = call(server, "publish_split", receipt=RECEIPT)
    assert page["protected"] is False
    url = f"{server}/{page['slug']}"
    httpx2.put(
        f"{server}/api/files/{page['slug']}/password",
        json={"password": PASSWORD},
        headers=AUTH,
    ).raise_for_status()

    update = {"receipt": RECEIPT, "slug": page["slug"], "overwrite": True}

    assert call(server, "publish_split", **update)["protected"] is True
    assert httpx2.get(url).status_code == 401


def test_list_shows_protected_pages(server: str) -> None:
    call(server, "publish_page", html="x", slug="locked", password=PASSWORD)
    call(server, "publish_page", html="x", slug="open")

    files = call(server, "list_pages")["files"]

    assert {page["slug"]: page["protected"] for page in files} == {
        "locked": True,
        "open": False,
    }


def test_get_page_reads_a_locked_page_with_a_key(server: str) -> None:
    call(server, "publish_page", html="<p>1", slug="report", password=PASSWORD)

    assert read_page(server, "report") == "<p>1"


def test_get_page_says_a_big_locked_page_needs_the_key(
    server: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = "x" * (_MCP_MAX_READ + 1)
    monkeypatch.setattr(settings, "max_upload_bytes", len(html))
    call(server, "publish_page", html=html, slug="big", password=PASSWORD)

    with pytest.raises(ToolError, match=f"{BASE_URL}/big with the API key"):
        read_page(server, "big")

    url = f"{server}/big"
    assert httpx2.get(url).status_code == 401
    assert httpx2.get(url, headers=AUTH).text == html


@pytest.mark.parametrize("password", ["short", ""])
def test_bad_password_explains_itself(
    server: str, settings: Settings, password: str
) -> None:
    with pytest.raises(ToolError, match="password must be 8 to 256 characters"):
        call(server, "publish_page", html="x", slug="report", password=password)
    assert list(settings.data_dir.iterdir()) == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"password": PASSWORD},
        {"html": "x", "password": [PASSWORD]},
        {"html": "x", "Password": PASSWORD},
    ],
)
def test_argument_errors_do_not_echo_the_password(
    server: str, settings: Settings, arguments: dict
) -> None:
    with pytest.raises(ToolError, match="invalid arguments") as error:
        call(server, "publish_page", **arguments)
    assert PASSWORD not in str(error.value)
    assert list(settings.data_dir.iterdir()) == []


def test_open_instance_get_page_refuses_locked(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    (settings.data_dir / "locked.locked").write_bytes(b"scrypt$x\n<p>secret")
    (settings.data_dir / "open.html").write_bytes(b"<p>hi")
    monkeypatch.setattr(settings, "allow_anonymous", True)
    monkeypatch.setattr(settings, "api_keys", set())

    with pytest.raises(ToolError, match="page passwords need API_KEYS"):
        get_page("locked")
    assert get_page("open") == "<p>hi"
