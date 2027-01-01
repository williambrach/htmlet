"""Filesystem storage. Each slug maps to ``{data_dir}/{slug}.html``, or, for a page
with a password, to ``{data_dir}/{slug}.locked``: the password hash on the first
line, then the HTML. The hash is opaque here.

Replacing a page is atomic (temp file, then rename). A new page claims its name
with O_EXCL, so two uploads can't take the same slug. A public one is then written
in place; a locked one is renamed over its claim.

A page that has a ``.locked`` file is locked, whatever else is on disk, and the
steps are ordered so that a crash between them leaves it that way: locking writes
``.locked`` before removing ``.html``, unlocking writes ``.html`` before removing
``.locked``, and deleting removes ``.html`` first. An older release ignores
``.locked``, so after a rollback a locked page gives 404 instead of being public.

One lock covers every read and change, so nobody sees new HTML with the old
password state.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .config import settings


class StorageFull(Exception):
    """Raised when the configured MAX_FILES limit would be exceeded."""


@dataclass(frozen=True)
class StoredFile:
    slug: str
    size: int
    modified: float
    protected: bool


@dataclass(frozen=True)
class StoredPage:
    html: bytes
    password_hash: str | None  # None for a public page


# Cached highest auto-slug number for this process. None until first scan.
_auto_high: int | None = None

_lock = threading.RLock()


def _path_for(slug: str, suffix: str = ".html") -> Path:
    """Resolve the on-disk path for a slug, refusing anything outside the data dir."""
    path = (settings.data_dir / f"{slug}{suffix}").resolve()
    if path.parent != settings.data_dir:
        raise ValueError(f"refusing path outside data dir: {path}")
    return path


def _split_locked(raw: bytes) -> tuple[str, bytes]:
    """Split a ``.locked`` file into (hash, HTML).

    A file without a hash line is damaged: it stays locked, with a hash ("") that
    no password matches.
    """
    line, newline, html = raw.partition(b"\n")
    if not newline:
        return "", b""
    return line.decode("utf-8", "replace"), html


def _locked_bytes(password_hash: str, html: bytes) -> bytes:
    return password_hash.encode("utf-8") + b"\n" + html


def read_page(slug: str) -> StoredPage | None:
    with _lock:
        # Try the locked file first, and fall back only if it is really absent:
        # any other error must not expose a leftover .html.
        try:
            raw = _path_for(slug, ".locked").read_bytes()
            password_hash, html = _split_locked(raw)
        except FileNotFoundError:
            pass
        else:
            return StoredPage(html, password_hash)
        try:
            html = _path_for(slug).read_bytes()
            return StoredPage(html, None)
        except FileNotFoundError:
            return None


def exists(slug: str) -> bool:
    with _lock:
        return _path_for(slug, ".locked").is_file() or _path_for(slug).is_file()


def read(slug: str) -> bytes | None:
    page = read_page(slug)
    return page.html if page else None


def _pages() -> dict[str, bool]:
    """Every slug on disk, mapped to whether it is locked."""
    pages: dict[str, bool] = {}
    with os.scandir(settings.data_dir) as entries:
        for entry in entries:
            slug, _, suffix = entry.name.rpartition(".")
            if suffix in ("html", "locked") and entry.is_file():
                pages[slug] = pages.get(slug, False) or suffix == "locked"
    return pages


def count_files() -> int:
    with _lock:
        return len(_pages())


def _ensure_capacity() -> None:
    if settings.max_files and count_files() >= settings.max_files:
        raise StorageFull(f"file limit reached ({settings.max_files})")


def write_atomic(path: Path, data: bytes) -> os.stat_result:
    """Write to a temp file next to ``path``, then rename it into place.

    Returns the file's stat, which a concurrent delete can no longer take away.
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            stat = os.fstat(handle.fileno())
        os.replace(tmp, path)
        return stat
    except BaseException:
        _silent_unlink(Path(tmp))
        raise


def _write_page(slug: str, data: bytes, password_hash: str | None) -> None:
    """Put the page on disk in the given state and remove the other state's file."""
    public = _path_for(slug)
    locked = _path_for(slug, ".locked")
    if password_hash is None:
        write_atomic(public, data)
        _silent_unlink(locked)
    else:
        write_atomic(locked, _locked_bytes(password_hash, data))
        _silent_unlink(public)


def save_new(slug: str, data: bytes, password_hash: str | None = None) -> bool:
    """Create a new page. Return False if the slug already exists.

    Claiming the name is atomic (O_EXCL); the content is written after that. An
    empty ``.locked`` claim is already locked.
    Raises StorageFull if the file-count limit is reached.
    """
    with _lock:
        _ensure_capacity()
        if exists(slug):
            return False
        suffix = ".html" if password_hash is None else ".locked"
        path = _path_for(slug, suffix)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as handle:
            if password_hash is None:
                handle.write(data)
                return True
        try:
            write_atomic(path, _locked_bytes(password_hash, data))
        except BaseException:
            _silent_unlink(path)
            raise
        return True


def save_overwrite(slug: str, data: bytes, password_hash: str | None = None) -> bool:
    """Atomically create-or-replace a page and return whether it is now locked.

    A hash of None keeps whatever password the page has.
    Enforces the file-count limit only when creating a new slug.
    """
    with _lock:
        page = read_page(slug)
        if page is None:
            _ensure_capacity()
        elif password_hash is None:
            password_hash = page.password_hash
        _write_page(slug, data, password_hash)
        return password_hash is not None


def set_password(slug: str, password_hash: str | None) -> bool:
    """Lock a page, change its password, or (None) unlock it.

    Return False if there is no such page, or if its ``.locked`` file is damaged
    (no hash line): rewriting that would lose what is left of it. Uploading again
    or deleting the page still works.
    """
    with _lock:
        page = read_page(slug)
        if page is None:
            return False
        damaged = page.password_hash == "" and (
            b"\n" not in _path_for(slug, ".locked").read_bytes()
        )
        if damaged:
            return False
        if password_hash is not None or page.password_hash is not None:
            _write_page(slug, page.html, password_hash)
        return True


def _scan_auto_high(prefix: str) -> int:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    highest = 0
    for slug in _pages():
        match = pattern.match(slug)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def save_auto(data: bytes, password_hash: str | None = None) -> str:
    """Save under the next free ``{prefix}-N`` slug and return it.

    A cached high-water mark saves rescanning for the highest number each time (the
    MAX_FILES check still counts files on every save). If the cache is stale or
    another process took the number, the O_EXCL create fails and the next is tried.
    """
    global _auto_high
    prefix = settings.slug_prefix
    with _lock:
        if _auto_high is None:
            _auto_high = _scan_auto_high(prefix)
        candidate = _auto_high + 1
        while True:
            slug = f"{prefix}-{candidate}"
            if save_new(slug, data, password_hash):  # may raise StorageFull
                _auto_high = candidate
                return slug
            candidate += 1  # slug taken (stale cache / race); try the next number


def delete(slug: str) -> bool:
    with _lock:
        deleted = False
        # .html first: see the module docstring.
        for suffix in (".html", ".locked"):
            try:
                _path_for(slug, suffix).unlink()
                deleted = True
            except FileNotFoundError:
                pass
        return deleted


def _stored_file(slug: str, protected: bool) -> StoredFile:
    suffix = ".locked" if protected else ".html"
    path = settings.data_dir / f"{slug}{suffix}"
    stat = path.stat()
    size = stat.st_size
    if protected:
        with path.open("rb") as handle:
            line = handle.readline()
        # Without a newline the file is damaged and has no HTML.
        size = size - len(line) if line.endswith(b"\n") else 0
    return StoredFile(slug=slug, size=size, modified=stat.st_mtime, protected=protected)


def find_file(slug: str) -> StoredFile | None:
    """A page's details without reading its HTML."""
    with _lock:
        if not exists(slug):
            return None
        protected = _path_for(slug, ".locked").is_file()
        return _stored_file(slug, protected)


def list_files(
    limit: int | None = None, offset: int = 0
) -> tuple[list[StoredFile], int]:
    """Return (page_of_files, total_count). Only the returned page is stat()ed."""
    with _lock:
        pages = _pages()
        # Order by filename, so "a-1" stays ahead of "a".
        slugs = sorted(pages, key=lambda slug: f"{slug}.html")
        total = len(slugs)
        end = None if limit is None else offset + limit
        files: list[StoredFile] = []
        for slug in slugs[offset:end]:
            files.append(_stored_file(slug, pages[slug]))
        return files, total


def _silent_unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
