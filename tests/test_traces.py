"""The trace API: who can read, what is stored, and how a trace is paged."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import traces
from app.config import Settings
from app.models import MAX_STEP_CHARS, MAX_STEPS, TraceUpload

from .conftest import API_KEY, AUTH, BASE_URL, LIMIT, READ_AUTH, READ_KEY, stored_files

REPO = "owner/name"


def trace(**changes: object) -> dict:
    return {
        "repo": REPO,
        "branch": "feature",
        "commit": "a" * 40,
        "agent": "claude-code",
        "session_id": "session-1",
        "title": "Add traces",
        "steps": [
            {"role": "user", "text": "Pridaj to, prosím – ďakujem"},
            {"role": "tool_call", "text": "command: ls", "tool": "Bash"},
            {"role": "tool_result", "text": "boom", "tool": "Bash", "error": True},
            {"role": "assistant", "text": "Done", "time": "2027-01-01T10:00:00Z"},
        ],
    } | changes


def push(client: TestClient, **changes: object) -> dict:
    response = client.post("/api/traces", json=trace(**changes), headers=AUTH)
    assert response.status_code == 200, response.text
    return response.json()


def listed(client: TestClient, **params: str | int) -> list[str]:
    query: dict[str, str | int] = {"repo": REPO} | params
    response = client.get("/api/traces", params=query, headers=AUTH)
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["traces"]]


# --- access --------------------------------------------------------------- #
def test_reading_needs_a_key(client: TestClient) -> None:
    saved = push(client)
    for path in ("/api/traces?repo=owner/name", f"/api/traces/{saved['id']}"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get(path, headers=AUTH).status_code == 200
        assert client.get(path, headers=READ_AUTH).status_code == 200
        bearer = {"Authorization": f"Bearer {READ_KEY}"}
        assert client.get(path, headers=bearer).status_code == 200


def test_read_key_can_only_read_traces(client: TestClient) -> None:
    saved = push(client)
    client.put("/api/files/page", content=b"x", headers=AUTH)

    attempts = [
        client.post("/api/traces", json=trace(), headers=READ_AUTH),
        client.delete(f"/api/traces/{saved['id']}", headers=READ_AUTH),
        client.post("/api/upload", content=b"x", headers=READ_AUTH),
        client.put("/api/files/page", content=b"y", headers=READ_AUTH),
        client.get("/api/files", headers=READ_AUTH),
        client.delete("/api/files/page", headers=READ_AUTH),
        client.post("/api/login", json={"key": READ_KEY}),
    ]
    assert [response.status_code for response in attempts] == [401] * len(attempts)
    assert client.get("/page").content == b"x"
    assert listed(client) == [saved["id"]]


def test_session_cookie_does_not_open_traces(client: TestClient) -> None:
    assert client.post("/api/login", json={"key": API_KEY}).status_code == 200
    browser = {"X-HS-Auth": "1"}
    assert client.get("/api/files", headers=browser).status_code == 200
    path = "/api/traces?repo=owner/name"
    assert client.get(path, headers=browser).status_code == 401


def test_open_instance_keeps_traces_closed(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = push(client)
    monkeypatch.setattr(settings, "allow_anonymous", True)
    monkeypatch.setattr(settings, "api_keys", set())

    assert client.get("/api/files").status_code == 200
    assert client.get(f"/api/traces/{saved['id']}").status_code == 401
    assert client.post("/api/traces", json=trace()).status_code == 401


@pytest.mark.parametrize("read_key", ["short", "change-me-please", API_KEY])
def test_bad_read_keys_stop_startup(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, read_key: str
) -> None:
    monkeypatch.setattr(settings, "read_keys", {read_key})
    with pytest.raises(RuntimeError, match="Refusing to start"):
        settings.validate()


# --- storing -------------------------------------------------------------- #
def test_round_trip(client: TestClient, settings: Settings) -> None:
    saved = push(client, pr=12)
    assert saved["url"] == f"{BASE_URL}/api/traces/{saved['id']}"
    assert saved["step_count"] == 4

    page = client.get(f"/api/traces/{saved['id']}", headers=AUTH).json()
    assert page["trace"] == saved
    assert page["next_offset"] is None
    assert [step["index"] for step in page["steps"]] == [0, 1, 2, 3]
    assert page["steps"][0]["text"] == "Pridaj to, prosím – ďakujem"
    assert page["steps"][2] == {
        "index": 2,
        "role": "tool_result",
        "text": "boom",
        "tool": "Bash",
        "time": None,
        "error": True,
    }

    # Traces don't show up as pages, and nobody can open them as one.
    assert client.get("/api/files", headers=AUTH).json()["total"] == 0
    assert client.get(f"/{saved['id']}").status_code == 404

    assert client.delete(f"/api/traces/{saved['id']}", headers=AUTH).status_code == 200
    assert client.get(f"/api/traces/{saved['id']}", headers=AUTH).status_code == 404
    assert list((settings.data_dir / "traces").iterdir()) == []


def test_pushing_a_session_again_replaces_its_trace(client: TestClient) -> None:
    first = push(client, pr=12)
    second = push(
        client, repo="Owner/Name", steps=[{"role": "user", "text": "only this"}]
    )
    assert second["id"] == first["id"]
    assert second["step_count"] == 1
    assert second["pr"] == 12  # a push without a PR number keeps the link
    assert listed(client) == [first["id"]]

    assert push(client, branch="other")["id"] != first["id"]
    assert push(client, session_id="session-2")["id"] != first["id"]


def test_trace_limit(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    push(client)
    monkeypatch.setattr(settings, "max_files", 1)
    full = client.post("/api/traces", json=trace(branch="other"), headers=AUTH)
    assert full.status_code == 507
    assert "trace limit" in full.json()["detail"]
    push(client, title="replacing still works")
    # Pages are counted separately.
    assert client.post("/api/upload", content=b"x", headers=AUTH).status_code == 201


@pytest.mark.parametrize(
    ("changes", "where"),
    [
        ({"repo": "name"}, "repo"),
        ({"repo": "owner/name\n"}, "repo"),
        ({"pr": 0}, "pr"),
        ({"commit": "main"}, "commit"),
        ({"agent": "Claude Code"}, "agent"),
        ({"steps": []}, "steps"),
        ({"steps": [{"role": "system", "text": "x"}]}, "steps.0.role"),
        (
            {"steps": [{"role": "user", "text": "x" * (MAX_STEP_CHARS + 1)}]},
            "payload too large",
        ),
    ],
)
def test_invalid_traces_are_explained(
    client: TestClient, settings: Settings, changes: dict, where: str
) -> None:
    response = client.post("/api/traces", json=trace(**changes), headers=AUTH)
    assert response.status_code in (413, 422)
    assert where in response.json()["detail"]
    assert stored_files(settings) == []


def test_step_length_is_capped(
    client: TestClient, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_upload_bytes", LIMIT * 10)
    steps = [{"role": "user", "text": "x" * (MAX_STEP_CHARS + 1)}]
    response = client.post("/api/traces", json=trace(steps=steps), headers=AUTH)
    assert response.status_code == 422
    assert "steps.0.text" in response.json()["detail"]


def test_a_body_full_of_bad_steps_stops_at_the_first() -> None:
    """Collecting an error for each would take gigabytes at the default size cap."""
    body = json.dumps(trace(steps=[0] * 10_000))
    with pytest.raises(ValidationError) as error:
        TraceUpload.model_validate_json(body)
    assert error.value.error_count() == 1


def test_step_count_is_capped() -> None:
    steps = [{"role": "user", "text": ""}] * (MAX_STEPS + 1)
    TraceUpload.model_validate(trace(steps=steps[1:]))
    with pytest.raises(ValidationError, match="at most 50000"):
        TraceUpload.model_validate(trace(steps=steps))


def test_deleted_while_reading(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    id_ = push(client)["id"]
    stored = traces.get(id_)
    traces.delete(id_)
    monkeypatch.setattr(traces, "get", lambda _: stored)
    assert client.get(f"/api/traces/{id_}", headers=AUTH).status_code == 404


def test_oversized_and_malformed_bodies(client: TestClient) -> None:
    def chunks() -> Iterator[bytes]:  # no Content-Length to reject up front
        for _ in range(11):
            yield b"x" * (LIMIT // 10)

    for content in (b"x" * (LIMIT + 1), chunks()):
        response = client.post("/api/traces", content=content, headers=AUTH)
        assert response.status_code == 413
        assert "payload too large" in response.json()["detail"]
    for content in (b"", b"{", b'{"repo": "\\ud83d"}'):
        response = client.post("/api/traces", content=content, headers=AUTH)
        assert response.status_code == 422
        assert "invalid trace" in response.json()["detail"]


# --- finding -------------------------------------------------------------- #
def test_finding_traces(client: TestClient) -> None:
    early = push(client, session_id="before the PR")["id"]
    linked = push(client, session_id="after", pr=12)["id"]
    other = push(client, session_id="else", branch="other", pr=13)["id"]
    push(client, repo="owner/another")

    assert sorted(listed(client)) == sorted([early, linked, other])
    assert listed(client, pr=12) == [linked]
    assert sorted(listed(client, branch="feature")) == sorted([early, linked])
    assert sorted(listed(client, pr=12, branch="feature")) == sorted([early, linked])
    assert listed(client, pr=99) == []
    assert listed(client, repo="OWNER/NAME", pr=13) == [other]


def test_listing_is_newest_first_and_paged(
    client: TestClient, settings: Settings
) -> None:
    ids = [push(client, session_id=str(n))["id"] for n in range(3)]
    for age, id_ in enumerate(ids):
        path = settings.data_dir / "traces" / f"{id_}.jsonl"
        os.utime(path, (1000 - age, 1000 - age))
    assert listed(client) == ids
    assert listed(client, limit=1, offset=1) == [ids[1]]


def test_bad_queries(client: TestClient) -> None:
    for query in ("", "?repo=name", "?repo=owner/name&pr=0"):
        assert client.get(f"/api/traces{query}", headers=AUTH).status_code == 422


@pytest.mark.parametrize(
    "id_", ["missing", "0" * 16, "..%2F..%2Fsecret", "A" * 16, "0" * 16 + "%0A"]
)
def test_unknown_ids(client: TestClient, settings: Settings, id_: str) -> None:
    (settings.data_dir / "secret.jsonl").write_text("{}")
    assert client.get(f"/api/traces/{id_}", headers=AUTH).status_code == 404
    assert client.delete(f"/api/traces/{id_}", headers=AUTH).status_code == 404
    assert (settings.data_dir / "secret.jsonl").exists()


# --- paging --------------------------------------------------------------- #
def read_all(client: TestClient, id_: str, **params: str | int) -> list[list[int]]:
    """Follow next_offset to the end; return the step indexes of each page."""
    pages, offset = [], 0
    while offset is not None:
        query: dict[str, str | int] = {"offset": offset} | params
        page = client.get(f"/api/traces/{id_}", params=query, headers=AUTH).json()
        pages.append([step["index"] for step in page["steps"]])
        offset = page["next_offset"]
    return pages


def test_pages_by_step_count(client: TestClient) -> None:
    id_ = push(client)["id"]
    assert read_all(client, id_, limit=3) == [[0, 1, 2], [3]]
    assert read_all(client, id_, limit=4) == [[0, 1, 2, 3]]
    assert read_all(client, id_, limit=1, conversation_only=True) == [[0], [3]]
    past_the_end = client.get(f"/api/traces/{id_}?offset=99", headers=AUTH).json()
    assert (past_the_end["steps"], past_the_end["next_offset"]) == ([], None)


def test_pages_stop_before_they_get_too_long(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Counts the steps as JSON: about 75 characters each, and two per quote.
    monkeypatch.setattr(traces, "PAGE_CHARS", 250)
    texts = ["x" * 60, "x" * 40, "x", "x" * 300, '"' * 50, '"' * 50]
    steps = [{"role": "user", "text": text} for text in texts]
    id_ = push(client, steps=steps)["id"]
    assert read_all(client, id_) == [[0, 1], [2], [3], [4], [5]]


def test_header_stays_on_one_line(client: TestClient, settings: Settings) -> None:
    id_ = push(client, title="two\nlines\u2028here")["id"]
    lines = (settings.data_dir / "traces" / f"{id_}.jsonl").read_bytes().split(b"\n")
    assert json.loads(lines[0])["title"] == "two\nlines\u2028here"
    assert len(lines) == 1 + 4 + 1


def test_read_key_does_not_open_a_locked_page(client: TestClient) -> None:
    """A full key opens any locked page; READ_KEYS must not."""
    client.put(
        "/api/files/report",
        files={"file": ("a.html", b"top secret")},
        data={"password": "correct horse"},
        headers=AUTH,
    ).raise_for_status()

    assert client.get("/report", headers=AUTH).content == b"top secret"
    refused = client.get("/report", headers=READ_AUTH)
    assert refused.status_code == 401
    assert b"top secret" not in refused.content
    for method in ("PUT", "DELETE"):
        path = "/api/files/report/password"
        assert client.request(method, path, headers=READ_AUTH).status_code == 401
