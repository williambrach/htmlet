"""Page passwords: cleaning, hashing, unlock tokens and attempt limiting.

Nothing here logs, and no exception carries a password or a hash.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import math
import re
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict

from .config import settings

PASSWORD_RULE = "password must be 8 to 256 characters"
_MIN_LENGTH = 8
_MAX_LENGTH = 256
# Refused before normalising: NFC gets slow on huge hostile strings, and nothing
# this long can compose down to _MAX_LENGTH.
_MAX_RAW_LENGTH = 4096

_N, _R, _P = 16384, 8, 1
_PREFIX = f"scrypt${_N}${_R}${_P}$"
# Only our own parameters, so a damaged or planted file can't demand huge memory.
_HASH_RE = re.compile(re.escape(_PREFIX) + r"([A-Za-z0-9_-]{22})\$([A-Za-z0-9_-]{43})")
# Each scrypt call needs 16 MiB and the container has 512 MB.
_slots = threading.BoundedSemaphore(2)
_SLOT_TIMEOUT = 2.0

_MAX_KEYS = 10_000
# Behind a proxy that trusts every hop a key is whatever the client sent.
_MAX_KEY_LENGTH = 64


class PasswordError(ValueError):
    """The password breaks the rules."""


class PasswordBusy(Exception):
    """Too many passwords are being hashed at once."""


# --- passwords ------------------------------------------------------------ #
def _normalise(password: str) -> str:
    return unicodedata.normalize("NFC", password)


def clean_password(raw: str) -> str:
    password = _normalise(raw) if len(raw) <= _MAX_RAW_LENGTH else ""
    if (
        not _MIN_LENGTH <= len(password) <= _MAX_LENGTH
        or not password.strip()
        # Cc: control characters. Cs: lone surrogates, which have no UTF-8 form.
        or any(unicodedata.category(c) in ("Cc", "Cs") for c in password)
    ):
        raise PasswordError(PASSWORD_RULE)
    return password


def _scrypt(password: str, salt: bytes) -> bytes:
    secret = _normalise(password).encode("utf-8", "surrogatepass")
    if not _slots.acquire(timeout=_SLOT_TIMEOUT):
        raise PasswordBusy("too many password checks at once")
    try:
        return hashlib.scrypt(secret, salt=salt, n=_N, r=_R, p=_P, dklen=32)
    finally:
        _slots.release()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)  # re-add the '=' padding stripped by _b64e
    return base64.urlsafe_b64decode(text + padding)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt)
    return f"{_PREFIX}{_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, stored: str) -> bool:
    match = _HASH_RE.fullmatch(stored)
    if match is None or len(password) > _MAX_RAW_LENGTH:
        return False
    encoded_salt, encoded_digest = match.groups()
    salt = _b64d(encoded_salt)
    presented_digest = _scrypt(password, salt)
    stored_digest = _b64d(encoded_digest)
    return hmac.compare_digest(presented_digest, stored_digest)


# --- unlock tokens -------------------------------------------------------- #
def _sign(slug: str, iat: str, stored: str) -> bytes:
    # The hash is part of the key: a new password kills old cookies, and they stay
    # unforgeable even when session_secret is guessable.
    key_material = b"htmlet-page::" + stored.encode("utf-8", "surrogatepass")
    key = hmac.new(settings.session_secret, key_material, hashlib.sha256).digest()
    message = f"{slug}\n{iat}".encode("utf-8", "surrogatepass")
    signature = hmac.new(key, message, hashlib.sha256).digest()
    return _b64e(signature).encode("ascii")


def make_unlock_token(slug: str, stored: str, now: float) -> str:
    iat = str(int(now))
    signature = _sign(slug, iat, stored).decode("ascii")
    return f"{iat}.{signature}"


def unlock_token_valid(token: str, slug: str, stored: str, now: float) -> bool:
    # A damaged file's hash is "" or a cut-off line. Both are guessable, so a
    # guessable session_secret would let anyone sign a cookie for them.
    if _HASH_RE.fullmatch(stored) is None:
        return False
    iat, _, sig = token.partition(".")
    # Bytes: compare_digest raises on non-ASCII strings.
    presented = sig.encode("utf-8", "surrogatepass")
    if not hmac.compare_digest(presented, _sign(slug, iat, stored)):
        return False
    # The signature matched, so iat is a number that make_unlock_token wrote.
    age = now - int(iat)
    return -300 <= age <= settings.session_max_age  # small clock-skew tolerance


# --- attempt limiting ----------------------------------------------------- #
class AttemptLimiter:
    """At most ``limit`` attempts per key in any ``window`` seconds, in memory."""

    def __init__(self, limit: int = 10, window: float = 60) -> None:
        self._limit = limit
        self._window = window
        self._lock = threading.Lock()
        # Least recently seen first, so that a full table drops the idlest key.
        self._hits: OrderedDict[str, list[float]] = OrderedDict()

    def attempt(self, key: str) -> int:
        """Count an attempt and return 0, or the whole seconds to wait."""
        key = key[:_MAX_KEY_LENGTH]
        with self._lock:
            now = time.monotonic()
            hits = [t for t in self._hits.get(key, ()) if now - t < self._window]
            wait = 0
            if len(hits) >= self._limit:
                oldest_age = now - hits[0]
                seconds_left = self._window - oldest_age
                wait = max(1, math.ceil(seconds_left))
            else:
                hits.append(now)
            self._hits[key] = hits
            self._hits.move_to_end(key)
            if len(self._hits) > _MAX_KEYS:
                self._hits.popitem(last=False)
            return wait

    def refund(self, key: str) -> None:
        """Take back the newest attempt for ``key``."""
        key = key[:_MAX_KEY_LENGTH]
        with self._lock:
            if hits := self._hits.get(key):
                hits.pop()


attempts = AttemptLimiter()
