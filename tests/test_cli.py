"""The stdlib CLI client, run against a real server on a local port."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from client.htmlet import main

from .conftest import API_KEY, BASE_URL

Run = Callable[..., str]


@pytest.fixture
def run(server: str, capsys: pytest.CaptureFixture[str]) -> Run:
    def _run(*args: str) -> str:
        main(["--server", server, "--key", API_KEY, *args])
        return capsys.readouterr().out

    return _run


def test_upload_list_get_delete(run: Run, tmp_path: Path) -> None:
    page = tmp_path / "source.txt"
    page.write_bytes(b"<h1>cli")
    output = tmp_path / "out.txt"

    assert run("upload", str(page)) == f"{BASE_URL}/html-1\n"
    assert run("upload", str(page), "--slug", "named") == f"{BASE_URL}/named\n"
    listing = run("list")
    assert "html-1" in listing and "named" in listing

    run("get", "named", "-o", str(output))
    assert output.read_bytes() == b"<h1>cli"

    assert run("delete", "named") == "deleted named\n"
    assert "named" not in run("list")


def test_server_errors_show_their_detail(run: Run, tmp_path: Path) -> None:
    page = tmp_path / "big.txt"
    page.write_bytes(b"x" * 10_001)

    with pytest.raises(SystemExit, match=r"error \(413\): payload too large"):
        run("upload", str(page))
    with pytest.raises(SystemExit, match=r"error \(404\): not found"):
        run("delete", "missing")
