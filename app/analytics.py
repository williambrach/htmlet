"""Page opens, counted on the server. Nothing about a visitor reaches the disk.

The database holds one counter per page, UTC day, kind and value. Counters of different
kinds are never linked, so they can't be combined to single someone out.

Visitors are told apart within a day by a keyed hash of the page, their shortened IP
address and their User-Agent. The key and the hashes stay in memory. The first open of a
new day replaces them, and a restart loses them: people who come back later that day
then count again.

Referrers and sources are whatever the request says: text to show, never to trust.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import re
import secrets
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlsplit

from fastapi import Request

from . import storage
from .config import settings
from .security import header_key_ok, session_cookie_valid

logger = logging.getLogger(__name__)

KEEP_DAYS = 760  # 25 months
# Anyone can send made-up referrers and sources. These bound the disk they take: how many
# different ones a page keeps a day, and how many new ones all pages do. The rest count
# as OTHER.
MAX_VALUES = 100
MAX_NEW_NAMES = 5_000
OTHER = "other"
# The same for visitors and memory. Past these, new visitors only count as opens.
MAX_PAGE_VISITORS = 20_000
MAX_VISITORS = 200_000
# Far longer than real ones, and short enough to search.
MAX_AGENT = 512
# How long, in seconds, a page waits to be counted before it is sent without that.
MAX_WAIT = 0.5
# How many names a list in the stats has at most.
TOP = 20

OPEN, VISITOR = "open", "visitor"
REFERRER, UTM_SOURCE = "referrer", "utm_source"
DEVICE, BROWSER, SYSTEM = "device", "browser", "system"
_KINDS = (OPEN, VISITOR, REFERRER, UTM_SOURCE, DEVICE, BROWSER, SYSTEM)

# Every browser's User-Agent starts with "Mozilla/". Bots that do the same give
# themselves away with one of these. "Cubot" is a phone.
_BOT = re.compile(
    r"compatible;|(?<!cu)bot|crawl|spider|slurp|preview|headless|externalhit"
    r"|lighthouse|\+https?:",
    re.IGNORECASE,
)
# The first match wins: Edge, Opera and others also call themselves Chrome and Safari.
_BROWSERS = (
    ("Edge", re.compile(r"Edg(e|A|iOS)?/")),
    ("Opera", re.compile(r"OPR/|Opera")),
    ("Samsung Internet", re.compile(r"SamsungBrowser/")),
    ("Firefox", re.compile(r"Firefox/|FxiOS/")),
    ("Chrome", re.compile(r"Chrome/|CriOS/|Chromium/")),
    ("Safari", re.compile(r"Safari/|AppleWebKit/")),
)
_SYSTEMS = (
    ("iOS", re.compile(r"iPhone|iPad|iPod")),
    ("Android", re.compile(r"Android")),
    ("Windows", re.compile(r"Windows")),
    ("ChromeOS", re.compile(r"CrOS")),
    ("macOS", re.compile(r"Macintosh")),
    ("Linux", re.compile(r"Linux")),
)
_DEVICES = (
    ("tablet", re.compile(r"iPad|Tablet|Android(?!.*Mobile)")),
    ("mobile", re.compile(r"Mobi|iPhone|iPod")),
    ("desktop", re.compile(r"Windows|Macintosh|CrOS|Linux|X11")),
)

_HOST = re.compile(r"[a-z0-9][a-z0-9.-]{0,99}")
# No "@", so an email address in a link is not kept.
_SOURCE = re.compile(r"\w[\w .-]{0,59}")


@dataclass(frozen=True)
class Totals:
    opens: int = 0
    last_opened: str | None = None  # a UTC day, e.g. "2027-01-31"


@dataclass(frozen=True)
class Day:
    day: str
    opens: int
    visitors: int


@dataclass(frozen=True)
class Stats:
    daily: list[Day]  # every day of the period, oldest first
    named: dict[str, list[tuple[str, int]]]  # by kind: names and their opens


class _Today:
    """What has to be known about today only: who opened which page, and how many names
    are new. In memory only.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._day = ""
        self._key = b""
        self._seen: dict[str, set[bytes]] = {}
        self._count = 0
        self._names = 0

    def start_day(self, day: str) -> bool:
        """Forget everyone if ``day`` is a new one, and return whether it is."""
        with self._lock:
            if day <= self._day:
                return False
            self._day = day
            self._key = secrets.token_bytes(32)
            self._seen = {}
            self._count = 0
            self._names = 0
            return True

    def take_name(self) -> bool:
        """Count a new name, and return whether there was room for it."""
        with self._lock:
            self._names += 1
            return self._names <= MAX_NEW_NAMES

    def is_new_visitor(self, slug: str, identity: str) -> bool:
        with self._lock:
            digest = self._digest(slug, identity)
            seen = self._seen.setdefault(slug, set())
            full = len(seen) >= MAX_PAGE_VISITORS or self._count >= MAX_VISITORS
            if full or digest in seen:
                return False
            seen.add(digest)
            self._count += 1
            return True

    def forget_visitor(self, slug: str, identity: str) -> None:
        """Undo ``is_new_visitor``, for an open that could not be counted."""
        with self._lock:
            seen = self._seen.get(slug, set())
            digest = self._digest(slug, identity)
            if digest in seen:
                seen.remove(digest)
                self._count -= 1

    def _digest(self, slug: str, identity: str) -> bytes:
        # The page is part of the hash, so nobody can be followed from page to page.
        message = f"{slug}\n{identity}".encode("utf-8", "surrogatepass")
        return hashlib.blake2b(message, key=self._key, digest_size=12).digest()

    def forget(self, slug: str) -> None:
        with self._lock:
            self._count -= len(self._seen.pop(slug, ()))


_today_only = _Today()

# Changes wait for each other here, in turn. SQLite's own waiting is a matter of luck,
# and in a burst some opens would wait for seconds.
_write_lock = threading.Lock()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(
        settings.data_dir / "analytics.sqlite3", timeout=MAX_WAIT / 2
    )
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def _connect_to_write() -> Iterator[sqlite3.Connection]:
    if not _write_lock.acquire(timeout=MAX_WAIT / 2):
        raise sqlite3.OperationalError("too many changes are waiting")
    try:
        with _connect() as db:
            yield db
    finally:
        _write_lock.release()


@contextmanager
def _logged(action: str) -> Iterator[None]:
    """Log a database error and go on: pages matter more than their counts."""
    try:
        yield
    except sqlite3.Error as exc:
        logger.warning("analytics: could not %s: %s", action, exc)


def initialize() -> None:
    with _logged("open the database"):
        _create_table()
        _clean_up()


def _create_table() -> None:
    with _connect_to_write() as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS counts ("
            "kind TEXT NOT NULL, slug TEXT NOT NULL, day TEXT NOT NULL, "
            "value TEXT NOT NULL, count INTEGER NOT NULL, "
            "PRIMARY KEY (kind, slug, day, value)) WITHOUT ROWID"
        )


# --- counting ------------------------------------------------------------- #
def record(slug: str, request: Request) -> None:
    """Count an open of a page, unless it comes from a bot or from the owner."""
    if not settings.analytics or not _is_page_load(request) or _is_owner(request):
        return
    today = _today().isoformat()
    with _logged(f"count an open of {slug}"):
        if _today_only.start_day(today):
            _clean_up()
        if _objects(request):
            _add(slug, today, [(OPEN, "")])
        else:
            _add_with_details(slug, today, request)
        # The page may have been deleted since it was read. Its counts must not stay:
        # a later page with this name would start with them.
        if not storage.exists(slug):
            delete(slug)


def _add_with_details(slug: str, today: str, request: Request) -> None:
    counted = [(OPEN, ""), *_details(request)]
    identity = _identity(request)
    is_new = _today_only.is_new_visitor(slug, identity)
    if is_new:
        counted.append((VISITOR, ""))
    try:
        _add(slug, today, counted)
    except sqlite3.Error:
        if is_new:
            _today_only.forget_visitor(slug, identity)
        raise


def _today() -> date:
    return datetime.now(UTC).date()


def _is_page_load(request: Request) -> bool:
    if request.method != "GET":  # HEAD only asks whether the page is there
        return False
    headers = request.headers
    agent = _agent(request)
    if not agent.startswith("Mozilla/") or _BOT.search(agent):
        return False
    purpose = headers.get("sec-purpose", "") + headers.get("purpose", "")
    if "prefetch" in purpose.lower():
        return False
    # Browsers send this over HTTPS: it is "image", "empty" (fetch) etc. otherwise.
    destination = headers.get("sec-fetch-dest", "document")
    return destination in {"document", "iframe", "frame"}


def _agent(request: Request) -> str:
    return request.headers.get("user-agent", "")[:MAX_AGENT]


def _is_owner(request: Request) -> bool:
    return header_key_ok(request) or session_cookie_valid(request)


def _objects(request: Request) -> bool:
    """Whether the browser asks not to be tracked. Then only the open is counted."""
    return request.headers.get("sec-gpc") == "1" or request.headers.get("dnt") == "1"


def _identity(request: Request) -> str:
    """What tells visitors apart. Only ever kept as a hash."""
    network = _network(request.client.host if request.client else "")
    return f"{network}\n{_agent(request)}"


def _details(request: Request) -> list[tuple[str, str]]:
    agent = _agent(request)
    details = [
        (DEVICE, _first_match(_DEVICES, agent)),
        (BROWSER, _first_match(_BROWSERS, agent)),
        (SYSTEM, _first_match(_SYSTEMS, agent)),
    ]
    if referrer := _referrer_host(request.headers.get("referer", "")):
        details.append((REFERRER, referrer))
    if settings.analytics_utm and (source := _utm_source(request)):
        details.append((UTM_SOURCE, source))
    return details


def _first_match(names: Iterable[tuple[str, re.Pattern[str]]], agent: str) -> str:
    return next((name for name, pattern in names if pattern.search(agent)), OTHER)


def _network(host: str) -> str:
    """A shortened IP address: without the last byte, or the first 48 bits of IPv6."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return ""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    prefix = 24 if isinstance(address, ipaddress.IPv4Address) else 48
    return str(ipaddress.ip_network((int(address), prefix), strict=False))


def _referrer_host(referrer: str) -> str:
    """The host of the page that linked here, unless it is an IP address.

    The path can hold private data, and the address can be the visitor's own.
    """
    try:
        host = urlsplit(referrer).hostname or ""
    except ValueError:
        return ""
    host = host.removeprefix("www.")
    return host if _HOST.fullmatch(host) and not _network(host) else ""


def _utm_source(request: Request) -> str:
    source = request.query_params.get("utm_source", "").strip().lower()
    return source if _SOURCE.fullmatch(source) else ""


def _add(slug: str, day: str, counted: list[tuple[str, str]]) -> None:
    with _connect_to_write() as db:
        for kind, value in counted:
            kept = value
            made_up = kind in (REFERRER, UTM_SOURCE)
            if made_up and not _has_room(db, kind, slug, day, value):
                kept = OTHER
            db.execute(
                "INSERT INTO counts(kind, slug, day, value, count) "
                "VALUES (?, ?, ?, ?, 1) ON CONFLICT(kind, slug, day, value) "
                "DO UPDATE SET count = count + 1",
                (kind, slug, day, kept),
            )


def _has_room(
    db: sqlite3.Connection, kind: str, slug: str, day: str, name: str
) -> bool:
    """Whether the page already has this name today or can take one more."""
    rows = db.execute(
        "SELECT value FROM counts WHERE kind = ? AND slug = ? AND day = ?",
        (kind, slug, day),
    )
    names = {value for (value,) in rows}
    return name in names or (len(names) < MAX_VALUES and _today_only.take_name())


def _clean_up() -> None:
    """Delete old days, and the counts of pages that are gone.

    Those are left behind when deleting them failed, or a page's file was removed by hand.
    """
    oldest = _today() - timedelta(days=KEEP_DAYS - 1)
    with _connect_to_write() as db:
        db.execute("DELETE FROM counts WHERE day < ?", (oldest.isoformat(),))
        rows = db.execute("SELECT DISTINCT slug FROM counts WHERE kind = ?", (OPEN,))
        for slug in [slug for (slug,) in rows if not storage.exists(slug)]:
            _delete_page(db, slug)


def delete(slug: str) -> None:
    """Forget a page's counts, so that a later page with its name starts at zero."""
    _today_only.forget(slug)
    with _logged(f"delete the counts of {slug}"), _connect_to_write() as db:
        _delete_page(db, slug)


def _delete_page(db: sqlite3.Connection, slug: str) -> None:
    marks = ", ".join("?" * len(_KINDS))
    db.execute(
        f"DELETE FROM counts WHERE kind IN ({marks}) AND slug = ?", (*_KINDS, slug)
    )


# --- reading -------------------------------------------------------------- #
def list_totals(slugs: list[str]) -> dict[str, Totals] | None:
    """Like ``totals``, or None when opens aren't counted or can't be read."""
    if settings.analytics:
        with _logged("read the opens"):
            return totals(slugs)
    return None


def totals(slugs: list[str]) -> dict[str, Totals]:
    """Opens of each page over all kept days. Pages never opened are left out."""
    marks = ", ".join("?" * len(slugs))
    with _connect() as db:
        rows = db.execute(
            "SELECT slug, SUM(count), MAX(day) FROM counts "
            f"WHERE kind = ? AND slug IN ({marks}) GROUP BY slug",
            (OPEN, *slugs),
        ).fetchall()
    return {slug: Totals(opens, last) for slug, opens, last in rows}


def read(slug: str, days: int) -> Stats:
    """A page's counts for the last ``days`` days, today included."""
    today = _today()
    period = [
        (today - timedelta(days=age)).isoformat() for age in reversed(range(days))
    ]
    marks = ", ".join("?" * len(_KINDS))
    with _connect() as db:
        rows = db.execute(
            "SELECT kind, day, value, count FROM counts "
            f"WHERE kind IN ({marks}) AND slug = ? AND day >= ?",
            (*_KINDS, slug, period[0]),
        ).fetchall()
    per_day: dict[tuple[str, str], int] = {}
    per_name: dict[str, dict[str, int]] = {kind: {} for kind in _KINDS}
    for kind, day, value, count in rows:
        per_day[kind, day] = count
        names = per_name[kind]
        names[value] = names.get(value, 0) + count
    daily = [
        Day(day, per_day.get((OPEN, day), 0), per_day.get((VISITOR, day), 0))
        for day in period
    ]
    named = {
        kind: sorted(names.items(), key=lambda item: (-item[1], item[0]))[:TOP]
        for kind, names in per_name.items()
        if kind not in (OPEN, VISITOR)
    }
    return Stats(daily, named)
