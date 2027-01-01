"""Page passwords: cleaning, hashing, unlock tokens and attempt limiting.

scrypt is deliberately slow, so the tests share one hash and hash as little as
they can.
"""

from __future__ import annotations

import threading
import unicodedata

import pytest

from app import passwords, security
from app.config import Settings

PASSWORD = "correct horse é"
STORED = "scrypt$16384$8$1$" + "A" * 22 + "$" + "A" * 43
OTHER = "scrypt$16384$8$1$" + "B" * 22 + "$" + "A" * 43
ERROR = "password must be 8 to 256 characters"


@pytest.fixture(scope="module")
def stored() -> str:
    return passwords.hash_password(PASSWORD)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr(passwords.time, "monotonic", lambda: now[0])
    return now


# --- review focus --------------------------------------------------------- #
@pytest.mark.parametrize(
    "damaged",
    [
        "",
        "x",
        "scrypt$1$2",
        "scrypt$99999999$8$1$AA$AA",
        "scrypt$é$8$1$é$é",
        "é\udcff",
        STORED.replace("16384", "32768"),
        STORED.replace("$8$", "$9$"),
        STORED[:-1],
        STORED + "A",
        STORED + "\n",
        STORED.replace("A" * 22, "é" * 22),
    ],
)
def test_damaged_hash_never_verifies(damaged: str) -> None:
    assert passwords.verify_password(PASSWORD, damaged) is False


def test_page_token_is_not_an_admin_session(settings: Settings) -> None:
    token = passwords.make_unlock_token("a", STORED, 1000.0)
    assert security.verify_session_token(token, 1000.0) is False


def test_token_dies_with_the_password(settings: Settings) -> None:
    token = passwords.make_unlock_token("a", STORED, 1000.0)
    assert passwords.unlock_token_valid(token, "a", STORED, 1000.0) is True
    assert passwords.unlock_token_valid(token, "a", OTHER, 1000.0) is False
    assert passwords.unlock_token_valid(token, "b", STORED, 1000.0) is False


@pytest.mark.parametrize(
    "token",
    ["", ".", "é.é", "9" * 5000 + ".x", "1000", "1000.", "1000.é", "\udcff.\udcff"],
)
def test_malformed_tokens(settings: Settings, token: str) -> None:
    assert passwords.unlock_token_valid(token, "a", STORED, 1000.0) is False


@pytest.mark.parametrize("damaged", ["", "h", STORED[:-1], STORED[:20]])
def test_damaged_hash_never_unlocks(settings: Settings, damaged: str) -> None:
    # The cookie an attacker who knows session_secret could sign for that value.
    token = passwords.make_unlock_token("a", damaged, 1000.0)
    assert passwords.unlock_token_valid(token, "a", damaged, 1000.0) is False


def test_attempts_are_counted_before_the_check() -> None:
    limiter = passwords.AttemptLimiter(limit=10, window=60)
    barrier = threading.Barrier(40)
    waits: list[int] = []

    def attempt() -> None:
        barrier.wait(timeout=10)
        waits.append(limiter.attempt("ip"))

    threads = [threading.Thread(target=attempt) for _ in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(waits) == 40
    assert waits.count(0) == 10


def test_limiter_memory_is_bounded() -> None:
    limiter = passwords.AttemptLimiter()
    for number in range(20_000):
        limiter.attempt(str(number))
    assert len(limiter._hits) <= 10_000


# --- cleaning ------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw",
    [
        "short",
        "x" * 257,
        "x" * 100_000,
        " " * 10,
        "abcdefgh\n",
        "abcd\x00efgh",
        "abcd\x7fefgh",
        "abcd\udcffefgh",
        "e\u0301" * 7,  # 14 code points, 7 once composed
    ],
)
def test_clean_password_rejects(raw: str) -> None:
    with pytest.raises(passwords.PasswordError) as error:
        passwords.clean_password(raw)
    assert str(error.value) == ERROR


def test_clean_password_normalises_and_keeps_spaces() -> None:
    assert issubclass(passwords.PasswordError, ValueError)
    assert passwords.clean_password("  cafe\u0301 au ") == "  café au "
    assert passwords.clean_password("x" * 8) == "x" * 8
    assert passwords.clean_password("e\u0301" * 256) == "é" * 256


# --- hashing -------------------------------------------------------------- #
def test_hash_line_and_round_trip(stored: str) -> None:
    scheme, n, r, p, salt, digest = stored.split("$")
    assert (scheme, n, r, p) == ("scrypt", "16384", "8", "1")
    assert (len(salt), len(digest)) == (22, 43)
    assert stored.isascii() and "\n" not in stored
    decomposed = unicodedata.normalize("NFD", PASSWORD)
    assert passwords.verify_password(decomposed, stored) is True
    assert passwords.verify_password(PASSWORD + " ", stored) is False


def test_hostile_password_never_verifies(stored: str) -> None:
    assert passwords.verify_password("abcdefg\udcff", stored) is False
    assert passwords.verify_password("x" * 100_000, stored) is False


def test_busy_when_both_slots_are_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(passwords, "_SLOT_TIMEOUT", 0.01)
    taken = [passwords._slots.acquire(blocking=False) for _ in range(3)]
    try:
        assert taken == [True, True, False]
        with pytest.raises(passwords.PasswordBusy):
            passwords.hash_password(PASSWORD)
        with pytest.raises(passwords.PasswordBusy):
            passwords.verify_password(PASSWORD, STORED)
    finally:
        for got in taken:
            if got:
                passwords._slots.release()


# --- tokens --------------------------------------------------------------- #
def test_token_age_window(settings: Settings) -> None:
    token = passwords.make_unlock_token("a", STORED, 1000.9)
    assert token.startswith("1000.")
    end = 1000.0 + settings.session_max_age

    def valid(now: float) -> bool:
        return passwords.unlock_token_valid(token, "a", STORED, now)

    assert valid(700.0) and valid(end)
    assert not valid(699.0) and not valid(end + 1)


def test_token_depends_on_the_session_secret(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = passwords.make_unlock_token("a", STORED, 1000.0)
    monkeypatch.setattr(settings, "session_secret", b"another-secret")
    assert passwords.unlock_token_valid(token, "a", STORED, 1000.0) is False


# --- limiter -------------------------------------------------------------- #
def test_limiter_waits_then_recovers(clock: list[float]) -> None:
    limiter = passwords.AttemptLimiter(limit=2, window=60)
    assert [limiter.attempt("ip") for _ in range(3)] == [0, 0, 60]
    assert limiter.attempt("other") == 0
    clock[0] += 59.5
    assert limiter.attempt("ip") == 1
    clock[0] += 0.5
    assert limiter.attempt("ip") == 0


def test_refund_removes_only_the_newest_attempt(clock: list[float]) -> None:
    limiter = passwords.AttemptLimiter(limit=2, window=60)
    limiter.attempt("ip")
    clock[0] += 30
    limiter.attempt("ip")
    limiter.refund("ip")
    limiter.refund("never seen")
    assert limiter.attempt("ip") == 0
    assert limiter.attempt("ip") == 30  # the first attempt still counts


def test_limiter_keys_are_cut_short() -> None:
    limiter = passwords.AttemptLimiter(limit=1, window=60)
    assert limiter.attempt("x" * 10_000) == 0
    assert max(map(len, limiter._hits)) == 64
    limiter.refund("x" * 10_000)
    assert limiter.attempt("x" * 10_000) == 0


def test_module_limiter() -> None:
    assert isinstance(passwords.attempts, passwords.AttemptLimiter)
