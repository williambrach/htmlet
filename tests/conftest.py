"""Shared fixtures: every test gets its own data dir and a known configuration.

``app.config.settings`` is a module-level singleton read from the environment at
import, so the tests patch its attributes instead of the environment. That also
keeps them independent of whatever is exported in the developer's shell.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from app import analytics, config, passwords, storage
from app.config import Settings
from app.main import app

API_KEY = "test-key-" + "k" * 32
AUTH = {"X-API-Key": API_KEY}
READ_KEY = "test-read-key-" + "r" * 32
READ_AUTH = {"X-API-Key": READ_KEY}
BASE_URL = "https://pages.example"
LIMIT = 10_000


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    values = {
        "data_dir": tmp_path.resolve(),
        "api_keys": {API_KEY},
        "read_keys": {READ_KEY},
        "allow_anonymous": False,
        "max_upload_bytes": LIMIT,
        "max_files": 100,
        "slug_prefix": "html",
        "base_url": BASE_URL,
        "serve_cache_control": config.DEFAULT_CACHE_CONTROL,
        "content_security_policy": config.DEFAULT_CSP,
        "analytics": True,
        "analytics_utm": True,
        "session_max_age": config.DEFAULT_SESSION_MAX_AGE,
        "session_secret": b"test-session-secret",
    }
    for name, value in values.items():
        monkeypatch.setattr(config.settings, name, value)
    monkeypatch.setattr(storage, "_auto_high", None)  # forget other tests' slugs
    monkeypatch.setattr(passwords, "attempts", passwords.AttemptLimiter())
    monkeypatch.setattr(analytics, "_today_only", analytics._Today())
    return config.settings


def stored_files(settings: Settings) -> list[str]:
    """What a test left in the data dir, without the databases made at startup."""
    names = (path.name for path in settings.data_dir.iterdir())
    return sorted(name for name in names if ".sqlite3" not in name)


@pytest.fixture
def client(settings: Settings) -> Iterator[TestClient]:
    """An unauthenticated client; pass ``headers=AUTH`` for write access."""
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def server(settings: Settings) -> Iterator[str]:
    """The base URL of a real server, for clients that need a socket."""
    server_config = uvicorn.Config(
        app, host="127.0.0.1", port=0, log_level="warning", ws="none"
    )
    instance = uvicorn.Server(server_config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not instance.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    port = instance.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(timeout=10)
