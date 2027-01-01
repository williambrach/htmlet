"""The stdlib CLI client, run against a real server on a local port."""

from __future__ import annotations

import getpass
import io
import json
import threading
import warnings
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import passwords, storage
from client import htmlet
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


@pytest.fixture
def redirect(server: str) -> Iterator[Callable[[int], str]]:
    """Start a proxy that only redirects to the server, e.g. from http to https."""
    proxies: list[HTTPServer] = []

    def _redirect(status: int) -> str:
        class Proxy(BaseHTTPRequestHandler):
            def answer(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(status)
                self.send_header("Location", f"{server}{self.path}")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_PUT = do_DELETE = answer  # noqa: N815

            def log_message(self, format: str, *args: object) -> None:
                pass

        proxy = HTTPServer(("127.0.0.1", 0), Proxy)
        proxies.append(proxy)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{proxy.server_port}"

    yield _redirect
    for proxy in proxies:
        proxy.shutdown()
        proxy.server_close()


@pytest.mark.parametrize(
    ("status", "command"),
    [
        (308, ["folder", "create", "team"]),
        (308, ["folder", "add", "team", "page"]),
        (308, ["folder", "remove", "team", "page"]),
        (308, ["folder", "delete", "team"]),
        (308, ["password", "page", "--remove"]),
        (308, ["delete", "page"]),
        # urllib turns this POST into a GET, which lists the folders instead.
        (301, ["folder", "create", "team"]),
    ],
)
def test_redirected_change_is_not_reported_as_done(
    redirect: Callable[[int], str],
    capsys: pytest.CaptureFixture[str],
    status: int,
    command: list[str],
) -> None:
    with pytest.raises(SystemExit, match="HTMLET_SERVER"):
        main(["--server", redirect(status), "--key", API_KEY, *command])
    assert capsys.readouterr().out == ""


PASSWORD = "correct horse"


@pytest.fixture
def page(tmp_path: Path) -> str:
    path = tmp_path / "page.txt"
    path.write_bytes(b"<h1>secret\r\n--x\x00\xff")
    return str(path)


@pytest.fixture
def password_file(tmp_path: Path) -> str:
    path = tmp_path / "password.txt"
    path.write_bytes(PASSWORD.encode() + b"\n")
    return str(path)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record requests instead of sending them; reply like a server without passwords."""
    calls: list[tuple[str, str]] = []

    def fake(method: str, url: str, **kwargs: object) -> tuple[int, bytes]:
        calls.append((method, url))
        return 200, json.dumps({"url": f"{BASE_URL}/old"}).encode()

    monkeypatch.setattr(htmlet, "_request", fake)
    return calls


def _stdin(monkeypatch: pytest.MonkeyPatch, data: bytes) -> None:
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=io.BytesIO(data)))


def _locked_with(slug: str, password: str) -> bool:
    stored = storage.read_page(slug)
    assert stored is not None and stored.password_hash is not None
    return passwords.verify_password(password, stored.password_hash)


@pytest.mark.parametrize("slug_args", [[], ["--slug", "named"]])
def test_upload_with_password_file(
    run: Run, page: str, password_file: str, slug_args: list[str]
) -> None:
    out = run("upload", page, *slug_args, "--password-file", password_file)

    slug = slug_args[1] if slug_args else "html-1"
    assert out == f"{BASE_URL}/{slug}\n"
    assert _locked_with(slug, PASSWORD)
    stored = storage.read_page(slug)
    assert stored is not None and stored.html == Path(page).read_bytes()


@pytest.mark.parametrize(
    ("content", "password"),
    [
        ("  pässwörd  \r\n".encode(), "  pässwörd  "),
        (b'pass"; name="file', 'pass"; name="file'),
        (b"\xef\xbb\xbfcorrect horse\r\n", "correct horse"),
    ],
)
def test_password_file_is_utf8_and_only_loses_its_newline(
    run: Run,
    page: str,
    monkeypatch: pytest.MonkeyPatch,
    content: bytes,
    password: str,
) -> None:
    _stdin(monkeypatch, content)

    run("upload", page, "--password-file", "-")

    assert _locked_with("html-1", password)


def test_password_set_and_remove(
    run: Run, page: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run("upload", page, "--slug", "named")
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": PASSWORD)

    out = run("password", "named", "--ask-password")
    assert PASSWORD not in out and f"{BASE_URL}/named" in out
    assert _locked_with("named", PASSWORD)

    assert f"{BASE_URL}/named" in run("password", "named", "--remove")
    stored = storage.read_page("named")
    assert stored is not None and stored.password_hash is None


@pytest.mark.parametrize("slug", ["named?", "named#"])
def test_password_slug_cannot_change_the_route(
    run: Run, page: str, password_file: str, slug: str
) -> None:
    run("upload", page, "--slug", "named")

    with pytest.raises(SystemExit, match=r"error \(4"):
        run("password", slug, "--password-file", password_file)

    stored = storage.read_page("named")
    assert stored is not None and stored.html == Path(page).read_bytes()


def test_list_marks_protected_pages(run: Run, page: str, password_file: str) -> None:
    run("upload", page, "--slug", "open")
    run("upload", page, "--slug", "shut", "--password-file", password_file)

    lines = {line.split()[0]: line for line in run("list").splitlines()}

    assert lines["shut"].endswith(f"{BASE_URL}/shut  (password)")
    assert lines["open"].endswith(f"{BASE_URL}/open")


def test_get_sends_the_key_for_a_locked_page(
    run: Run, page: str, password_file: str, tmp_path: Path
) -> None:
    run("upload", page, "--slug", "shut", "--password-file", password_file)
    output = tmp_path / "out.txt"

    run("get", "shut", "-o", str(output))

    assert output.read_bytes() == Path(page).read_bytes()


@pytest.mark.parametrize("name", ["shut", "shut.html"])
def test_get_without_key_explains(
    run: Run,
    server: str,
    page: str,
    password_file: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    run("upload", page, "--slug", "shut", "--password-file", password_file)
    monkeypatch.delenv("HTMLET_KEY", raising=False)

    with pytest.raises(SystemExit, match="--key") as failure:
        main(["--server", server, "get", name])

    assert "<" not in str(failure.value)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "content",
    [b"", b"\n", b"short", b"        ", b"two\nlines-here", b"x" * 257, b"\xff" * 9],
)
def test_bad_password_file_fails_before_upload(
    sent: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: bytes,
) -> None:
    password_file = tmp_path / "password.txt"
    password_file.write_bytes(content)
    # A page that can't be read: the password has to be refused first.
    missing = str(tmp_path / "missing.html")

    with pytest.raises(SystemExit, match="password"):
        main(
            [
                *["--server", "http://x", "--key", API_KEY, "upload", missing],
                *["--password-file", str(password_file)],
            ]
        )

    assert sent == []


def test_missing_password_file_is_not_named(
    run: Run, page: str, sent: list[tuple[str, str]]
) -> None:
    # Someone may pass the password itself by mistake.
    with pytest.raises(SystemExit) as failure:
        run("upload", page, "--password-file", PASSWORD)

    assert PASSWORD not in str(failure.value)
    assert sent == []


def test_password_cannot_be_an_argument(
    run: Run, page: str, sent: list[tuple[str, str]]
) -> None:
    with pytest.raises(SystemExit):
        run("upload", page, "--password", PASSWORD)

    assert sent == []


def test_page_and_password_cannot_both_be_stdin(
    run: Run, sent: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _stdin(monkeypatch, PASSWORD.encode())

    with pytest.raises(SystemExit, match="stdin"):
        run("upload", "-", "--password-file", "-")

    assert sent == []


def test_prompt_mismatch_fails(
    run: Run,
    page: str,
    sent: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter([PASSWORD, "battery staple"])
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": next(answers))

    with pytest.raises(SystemExit, match="match"):
        run("upload", page, "--ask-password")

    assert sent == []


def test_prompt_that_would_echo_fails(
    run: Run,
    page: str,
    sent: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def echoing(prompt: str = "") -> str:
        warnings.warn("echo", getpass.GetPassWarning, stacklevel=2)
        return PASSWORD

    monkeypatch.setattr(getpass, "getpass", echoing)

    with pytest.raises(SystemExit, match="--password-file"):
        run("upload", page, "--ask-password")

    assert sent == []


@pytest.mark.parametrize("command", ["upload", "password"])
def test_server_that_ignores_the_password_is_reported(
    run: Run,
    page: str,
    password_file: str,
    sent: list[tuple[str, str]],
    command: str,
) -> None:
    target = page if command == "upload" else "old"

    with pytest.raises(SystemExit, match=f"{BASE_URL}/old is PUBLIC") as failure:
        run(command, target, "--password-file", password_file)

    assert PASSWORD not in str(failure.value)
    assert len(sent) == 1
