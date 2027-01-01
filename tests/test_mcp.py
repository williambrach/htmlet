"""The MCP server, driven by a real MCP client against a real server."""

from __future__ import annotations

import asyncio
import json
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

from app import traces
from app.config import Settings
from app.main import _MCP_MAX_READ, _mcp_auth, get_page
from app.models import MAX_STEP_CHARS
from app.security import ApiKeyVerifier

from .conftest import API_KEY, AUTH, BASE_URL, LIMIT, READ_KEY, stored_files
from .test_split import RECEIPT, data_of

INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
ACCEPT = {"Accept": "application/json, text/event-stream"}
PASSWORD = "correct horse"


def connect(server: str, key: str = API_KEY) -> Client:
    return Client(StreamableHttpTransport(f"{server}/mcp", auth=key))


def call(server: str, tool: str, *, key: str = API_KEY, **arguments: object) -> Any:  # noqa: ANN401
    """Call one tool and return its structured result."""

    async def _call() -> object:
        async with connect(server, key) as client:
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
def list_tools(server: str, key: str) -> dict[str, bool | None]:
    """The tools a key can see, with their read-only hints."""

    async def _list() -> dict[str, bool | None]:
        async with connect(server, key) as client:
            tools = await client.list_tools()
        return {
            tool.name: tool.annotations.read_only_hint if tool.annotations else None
            for tool in tools
        }

    return asyncio.run(_list())


def test_tools_are_listed(server: str) -> None:
    assert list_tools(server, API_KEY) == {
        "publish_page": None,
        "publish_split": None,
        "list_pages": True,
        "get_page": True,
        "get_page_stats": True,
        "delete_page": None,
        "list_folders": True,
        "create_folder": None,
        "add_to_folder": None,
        "remove_from_folder": None,
        "delete_folder": None,
        "list_traces": True,
        "get_trace": True,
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
    update: dict[str, Any] = {"receipt": RECEIPT, "slug": slug, "finished_link": link}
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
    assert stored_files(settings) == []


def test_file_limit_applies(
    server: str, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_files", 1)
    call(server, "publish_page", html="x")
    with pytest.raises(ToolError, match="file limit reached"):
        call(server, "publish_page", html="x")


# --- traces --------------------------------------------------------------- #
def push_trace(server: str, **changes: object) -> dict:
    body = {
        "repo": "owner/name",
        "branch": "feature",
        "pr": 12,
        "agent": "claude-code",
        "session_id": "session-1",
        "steps": [
            {"role": "user", "text": "Add traces"},
            {"role": "tool_call", "text": "command: ls", "tool": "Bash"},
            {"role": "assistant", "text": "Done – hotovo"},
        ],
    } | changes
    response = httpx2.post(f"{server}/api/traces", json=body, headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def read_trace(server: str, key: str = API_KEY, **arguments: object) -> str:
    """Call get_trace, which returns its page as JSON text."""

    async def _read() -> str:
        async with connect(server, key) as client:
            result = await client.call_tool("get_trace", arguments)
        assert result.structured_content is None  # the page is sent only once
        [block] = result.content
        return block.text

    return asyncio.run(_read())


@pytest.mark.parametrize("key", [API_KEY, READ_KEY])
def test_reviewer_finds_and_reads_a_trace(server: str, key: str) -> None:
    saved = push_trace(server)

    found = call(server, "list_traces", key=key, repo="owner/name", pr=12)
    assert found["traces"] == [saved]

    first = json.loads(read_trace(server, key, trace_id=saved["id"], limit=2))
    assert first["trace"] == saved
    assert [step["text"] for step in first["steps"]] == ["Add traces", "command: ls"]
    rest = json.loads(
        read_trace(server, key, trace_id=saved["id"], offset=first["next_offset"])
    )
    assert [step["text"] for step in rest["steps"]] == ["Done – hotovo"]
    assert rest["next_offset"] is None

    talk = json.loads(
        read_trace(server, key, trace_id=saved["id"], conversation_only=True)
    )
    assert [step["index"] for step in talk["steps"]] == [0, 2]


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("\x01" * MAX_STEP_CHARS, 2),  # the longest step there is, as JSON
        ('"' * 400, 300),
        ("ok", 2_000),
    ],
)
def test_trace_pages_fit_into_a_model(
    server: str,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    count: int,
) -> None:
    monkeypatch.setattr(settings, "max_upload_bytes", 5_000_000)
    step = {"role": "tool_result", "text": text, "tool": "Bash", "time": "2027-01-01"}
    id_ = push_trace(server, steps=[step] * count)["id"]

    page = read_trace(server, trace_id=id_, limit=1000)
    assert json.loads(page)["steps"][0]["text"] == text
    assert len(page) <= 150_000  # the most claude.ai takes from a tool
    if len(text) < 1000:
        assert len(page) <= traces.PAGE_CHARS + 1_000  # the trace's own details


def test_read_key_only_gets_the_trace_tools(server: str) -> None:
    call(server, "publish_page", html="original", slug="page")
    assert list_tools(server, READ_KEY) == {"list_traces": True, "get_trace": True}

    attempts = [
        ("publish_page", {"html": "x", "slug": "page", "overwrite": True}),
        ("publish_split", {"receipt": RECEIPT, "slug": "page", "overwrite": True}),
        ("list_pages", {}),
        ("get_page", {"slug": "page"}),
        ("get_page_stats", {"slug": "page"}),
        ("delete_page", {"slug": "page"}),
    ]
    for tool, arguments in attempts:
        with pytest.raises(ToolError, match="insufficient permissions"):
            call(server, tool, key=READ_KEY, **arguments)
    assert httpx2.get(f"{server}/page").content == b"original"


def test_trace_errors_explain_themselves(server: str) -> None:
    for trace_id in ("missing", "0" * 16, "../page"):
        with pytest.raises(ToolError, match="not found"):
            call(server, "get_trace", trace_id=trace_id)
    with pytest.raises(ToolError):
        call(server, "list_traces", repo="not-a-repo")


def test_open_instance_hides_the_trace_tools(tmp_path: Path) -> None:
    """Auth is fixed at import, so an open instance needs a fresh process."""
    script = """
import json
from fastapi.testclient import TestClient
from app.main import app

def rpc(client, method, params):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {"Accept": "application/json, text/event-stream", "Host": "localhost"}
    response = client.post("/mcp", json=body, headers=headers)
    data = [line[6:] for line in response.text.splitlines() if line[:6] == "data: "]
    return json.loads(data[-1] if data else response.text)

with TestClient(app) as client:
    tools = rpc(client, "tools/list", {})["result"]["tools"]
    print(json.dumps(sorted(tool["name"] for tool in tools)))
    arguments = {"repo": "owner/name"}
    call = rpc(client, "tools/call", {"name": "list_traces", "arguments": arguments})
    print(json.dumps("error" in call or call["result"].get("isError", False)))
"""
    env = os.environ | {
        "ALLOW_ANONYMOUS_UPLOAD": "true",
        "API_KEYS": "",
        "API_KEY": "",
        "READ_KEYS": "",
        "DATA_DIR": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    tools, denied = (json.loads(line) for line in result.stdout.splitlines())
    assert tools == [
        "add_to_folder",
        "create_folder",
        "delete_folder",
        "delete_page",
        "get_page",
        "get_page_stats",
        "list_folders",
        "list_pages",
        "publish_page",
        "publish_split",
        "remove_from_folder",
    ]
    assert denied is True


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

    update: dict[str, Any] = {
        "receipt": RECEIPT,
        "slug": page["slug"],
        "overwrite": True,
    }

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
    assert stored_files(settings) == []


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
    assert stored_files(settings) == []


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
