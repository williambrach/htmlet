"""Locked pages on disk: ``{slug}.locked`` is a hash line followed by the HTML."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import storage
from app.config import Settings

HASH = "scrypt$fake-hash"


@pytest.fixture
def data_dir(settings: Settings) -> Path:
    return settings.data_dir


def _names(data_dir: Path) -> set[str]:
    return {p.name for p in data_dir.iterdir()}


def test_overwrite_keeps_the_password(data_dir: Path) -> None:
    assert storage.save_new("a", b"<p>", HASH)
    assert storage.save_overwrite("a", b"new") is True
    assert storage.read_page("a") == storage.StoredPage(b"new", HASH)
    assert _names(data_dir) == {"a.locked"}


def test_locked_file_wins_over_a_leftover_html(data_dir: Path) -> None:
    (data_dir / "a.locked").write_bytes(HASH.encode() + b"\nsecret")
    (data_dir / "a.html").write_bytes(b"stale")
    assert storage.read_page("a") == storage.StoredPage(b"secret", HASH)
    files, total = storage.list_files()
    assert total == 1 and storage.count_files() == 1
    assert (files[0].slug, files[0].size, files[0].protected) == ("a", 6, True)


@pytest.mark.parametrize("content", [b"", b"no newline here"])
def test_damaged_locked_file_stays_locked(data_dir: Path, content: bytes) -> None:
    (data_dir / "a.locked").write_bytes(content)
    (data_dir / "a.html").write_bytes(b"stale")
    assert storage.read_page("a") == storage.StoredPage(b"", "")
    assert storage.list_files()[0][0].size == 0
    assert storage.save_overwrite("a", b"new") is True
    assert storage.read_page("a") == storage.StoredPage(b"new", "")


@pytest.mark.parametrize("content", [b"", b"no newline here"])
@pytest.mark.parametrize("new_hash", [None, HASH])
def test_set_password_leaves_a_damaged_file_alone(
    data_dir: Path, content: bytes, new_hash: str | None
) -> None:
    (data_dir / "a.locked").write_bytes(content)
    assert storage.set_password("a", new_hash) is False
    assert _names(data_dir) == {"a.locked"}
    assert (data_dir / "a.locked").read_bytes() == content


def test_new_page_respects_a_locked_slug(data_dir: Path) -> None:
    (data_dir / "a.locked").write_bytes(HASH.encode() + b"\nsecret")
    assert storage.save_new("a", b"public") is False
    assert storage.save_new("a", b"public", HASH) is False
    assert _names(data_dir) == {"a.locked"}
    assert storage.exists("a")


def test_new_locked_page_respects_a_public_slug(data_dir: Path) -> None:
    assert storage.save_new("a", b"public")
    assert storage.save_new("a", b"secret", HASH) is False
    assert _names(data_dir) == {"a.html"}


def test_auto_slug_skips_locked_numbers(data_dir: Path) -> None:
    (data_dir / "html-3.locked").write_bytes(HASH.encode() + b"\n")
    assert storage.save_auto(b"<p>", HASH) == "html-4"
    assert storage.read_page("html-4") == storage.StoredPage(b"<p>", HASH)
    assert "html-4.html" not in _names(data_dir)


@pytest.mark.parametrize("both", [False, True])
def test_delete_removes_both_files(data_dir: Path, both: bool) -> None:
    storage.save_new("a", b"<p>", HASH)
    if both:
        (data_dir / "a.html").write_bytes(b"stale")
    assert storage.delete("a") is True
    assert _names(data_dir) == set()
    assert storage.delete("a") is False


def test_html_with_newlines_round_trips(data_dir: Path) -> None:
    html = b"\n\r\n<p>\n"
    storage.save_new("a", html, HASH)
    assert storage.read_page("a") == storage.StoredPage(html, HASH)
    assert storage.read("a") == html
    assert storage.list_files()[0][0].size == len(html)


def test_public_and_missing_pages(data_dir: Path) -> None:
    assert storage.save_new("a", b"<p>")
    assert storage.read_page("a") == storage.StoredPage(b"<p>", None)
    assert storage.save_overwrite("a", b"new") is False
    assert storage.list_files()[0][0].protected is False
    assert storage.read_page("missing") is None
    assert storage.read("missing") is None


def test_set_password_locks_and_unlocks(data_dir: Path) -> None:
    storage.save_new("a", b"\n<p>")
    assert storage.set_password("a", HASH) is True
    assert _names(data_dir) == {"a.locked"}
    assert storage.set_password("a", "other") is True
    assert storage.read_page("a") == storage.StoredPage(b"\n<p>", "other")
    assert storage.set_password("a", None) is True
    assert _names(data_dir) == {"a.html"}
    assert storage.set_password("a", None) is True
    assert storage.read_page("a") == storage.StoredPage(b"\n<p>", None)
    assert storage.set_password("missing", None) is False
    assert storage.set_password("missing", HASH) is False
    assert _names(data_dir) == {"a.html"}


def test_overwrite_with_a_password_locks(data_dir: Path) -> None:
    storage.save_new("a", b"old")
    assert storage.save_overwrite("a", b"new", HASH) is True
    assert _names(data_dir) == {"a.locked"}


@pytest.mark.parametrize("action", ["lock", "overwrite", "unlock", "delete"])
def test_a_crash_between_steps_leaves_the_page_locked(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    if action in ("lock", "overwrite"):
        storage.save_new("a", b"<p>")
    else:
        storage.save_new("a", b"<p>", HASH)
        (data_dir / "a.html").write_bytes(b"stale")
    real = Path.unlink

    def crash(self: Path, missing_ok: bool = False) -> None:
        if self.suffix == (".html" if action in ("lock", "overwrite") else ".locked"):
            raise OSError("crash")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", crash)
    steps = {
        "lock": lambda: storage.set_password("a", HASH),
        "overwrite": lambda: storage.save_overwrite("a", b"new", HASH),
        "unlock": lambda: storage.set_password("a", None),
        "delete": lambda: storage.delete("a"),
    }
    with pytest.raises(OSError):
        steps[action]()
    page = storage.read_page("a")
    assert page is not None and page.password_hash == HASH


def test_failed_new_locked_page_leaves_nothing(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(storage.os, "replace", fail)
    with pytest.raises(OSError):
        storage.save_new("a", b"<p>", HASH)
    assert _names(data_dir) == set()


def test_capacity_counts_slugs_not_files(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_files", 2)
    storage.save_new("a", b"<p>", HASH)
    (settings.data_dir / "a.html").write_bytes(b"stale")
    assert storage.save_new("b", b"<p>", HASH)
    assert storage.save_overwrite("a", b"new") is True
    with pytest.raises(storage.StorageFull):
        storage.save_new("c", b"<p>", HASH)
    with pytest.raises(storage.StorageFull):
        storage.save_overwrite("c", b"<p>")
