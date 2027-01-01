"""The folder tools, driven by a real MCP client against a real server."""

from __future__ import annotations

import json

import httpx2
import pytest
from fastmcp.exceptions import ToolError

from app import folders, storage

from .conftest import AUTH, BASE_URL, READ_KEY
from .test_mcp import PASSWORD, call

TEAM = f"{BASE_URL}/f/team"


def info(slug: str, page_count: int) -> dict:
    return {"slug": slug, "url": f"{BASE_URL}/f/{slug}", "page_count": page_count}


def test_folder_lifecycle(server: str) -> None:
    for slug in ("report", "notes"):
        call(server, "publish_page", html="<p>hi", slug=slug)

    assert call(server, "create_folder", folder="team") == info("team", 0)
    added = call(server, "add_to_folder", folder="team", slug="report")
    assert added == info("team", 1)
    added = call(server, "add_to_folder", folder="team", slug="notes")
    assert added == info("team", 2)
    picker = httpx2.get(f"{server}/f/team").text
    assert 'href="/report"' in picker and 'href="/notes"' in picker

    removed = call(server, "remove_from_folder", folder="team", slug="notes")
    assert removed == info("team", 1)
    assert 'href="/notes"' not in httpx2.get(f"{server}/f/team").text

    assert call(server, "delete_folder", folder="team") == {"deleted": "team"}
    assert httpx2.get(f"{server}/f/team").status_code == 404
    for slug in ("report", "notes"):
        assert httpx2.get(f"{server}/{slug}").status_code == 200


def test_adding_to_another_folder_moves_the_page(server: str) -> None:
    call(server, "publish_page", html="x", slug="report")
    for folder in ("old", "new"):
        call(server, "create_folder", folder=folder)
        call(server, "add_to_folder", folder=folder, slug="report")

    listed = call(server, "list_folders")["folders"]
    assert listed == [info("new", 1), info("old", 0)]


def test_folders_are_listed_in_parts(server: str) -> None:
    for folder in ("a", "b", "c"):
        call(server, "create_folder", folder=folder)

    part = call(server, "list_folders", limit=2, offset=1)
    assert part == {
        "total": 3,
        "count": 2,
        "offset": 1,
        "limit": 2,
        "folders": [info("b", 0), info("c", 0)],
    }


def test_list_pages_of_one_folder(server: str) -> None:
    call(server, "create_folder", folder="team")
    for slug in ("a", "b", "c", "other"):
        call(server, "publish_page", html="<p>hi", slug=slug)
    call(server, "publish_page", html="<p>hi", slug="d", password=PASSWORD)
    for slug in ("a", "b", "c", "d"):
        call(server, "add_to_folder", folder="team", slug=slug)

    everything = call(server, "list_pages")
    assert everything["total"] == 5

    part = call(server, "list_pages", folder="team", limit=2, offset=2)
    assert (part["total"], part["count"]) == (4, 2)
    assert [(page["slug"], page["protected"]) for page in part["files"]] == [
        ("c", False),
        ("d", True),
    ]
    # The same details as in the full list.
    assert part["files"][0] in everything["files"]

    call(server, "create_folder", folder="empty")
    assert call(server, "list_pages", folder="empty")["files"] == []


def test_locked_page_stays_locked_in_a_folder(server: str) -> None:
    call(server, "publish_page", html="<p>top", slug="secret", password=PASSWORD)
    call(server, "create_folder", folder="team")
    call(server, "add_to_folder", folder="team", slug="secret")

    assert 'href="/secret"' in httpx2.get(f"{server}/f/team").text
    assert httpx2.get(f"{server}/secret").status_code == 401


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("create_folder", {"folder": "team"}, "folder 'team' already exists"),
        ("create_folder", {"folder": "../x"}, "invalid slug"),
        ("create_folder", {"folder": "api"}, "invalid slug"),
        ("add_to_folder", {"folder": "team", "slug": "missing"}, "page not found"),
        ("add_to_folder", {"folder": "missing", "slug": "page"}, "folder not found"),
        ("add_to_folder", {"folder": "team", "slug": "../x"}, "invalid slug"),
        ("add_to_folder", {"folder": "../x", "slug": "page"}, "invalid slug"),
        ("remove_from_folder", {"folder": "team", "slug": "page"}, "not in folder"),
        ("remove_from_folder", {"folder": "../x", "slug": "page"}, "invalid slug"),
        ("delete_folder", {"folder": "missing"}, "folder not found"),
        ("delete_folder", {"folder": "../x"}, "invalid slug"),
        ("list_pages", {"folder": "missing"}, "folder not found"),
        ("list_pages", {"folder": "../x"}, "invalid slug"),
    ],
)
def test_folder_errors_explain_themselves(
    server: str, tool: str, arguments: dict, message: str
) -> None:
    call(server, "publish_page", html="x", slug="page")
    call(server, "create_folder", folder="team")

    with pytest.raises(ToolError, match=message):
        call(server, tool, **arguments)
    assert folders.list_all() == [folders.Folder("team", [])]


def test_read_key_opens_no_folder_tool(server: str) -> None:
    call(server, "publish_page", html="x", slug="page")
    call(server, "create_folder", folder="team")
    call(server, "add_to_folder", folder="team", slug="page")

    attempts = [
        ("list_folders", {}),
        ("list_pages", {"folder": "team"}),
        ("create_folder", {"folder": "mine"}),
        ("add_to_folder", {"folder": "team", "slug": "page"}),
        ("remove_from_folder", {"folder": "team", "slug": "page"}),
        ("delete_folder", {"folder": "team"}),
    ]
    for tool, arguments in attempts:
        with pytest.raises(ToolError, match="insufficient permissions"):
            call(server, tool, key=READ_KEY, **arguments)
    assert folders.list_all() == [folders.Folder("team", ["page"])]


def test_replies_stay_small_for_a_big_folder(server: str) -> None:
    """The API sends every page of every folder; a model would choke on that."""
    call(server, "create_folder", folder="big")
    for number in range(90):
        slug = f"a-page-with-quite-a-long-name-{number:03}"
        storage.save_new(slug, b"x")
        assert folders.assign("big", slug)

    assert len(httpx2.get(f"{server}/api/folders", headers=AUTH).text) > 9_000
    listed = call(server, "list_folders")
    assert listed["folders"] == [info("big", 90)]
    assert len(json.dumps(listed)) < 300
