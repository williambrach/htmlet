"""``htmlet trace``: finding, cleaning and pushing sessions, against a real server.

Sessions, the repository and GitHub's ``gh`` are stand-ins made in a temp folder; no
test reads this machine's own sessions.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from app import traces as store
from app.config import Settings
from app.models import TraceUpload
from client import traces
from client.htmlet import main

from .conftest import API_KEY, BASE_URL

FAKE = "a1B2c3D4e5F6" * 4  # looks like a key, is none
Run = Callable[..., tuple[str, str]]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for name in list(os.environ):  # this machine's own secrets must not matter
        if traces._names_secret(name):
            monkeypatch.delenv(name)
    return home


def git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    command = ["git", "-C", str(repo), *identity, *args]
    return subprocess.run(
        command, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout of owner/name on the branch 'feature'."""
    repo = home / "code" / "my.repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "x")
    git(repo, "checkout", "-q", "-b", "feature")
    git(repo, "remote", "add", "origin", "git@github.com:owner/name.git")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def run(server: str, capsys: pytest.CaptureFixture[str]) -> Run:
    def _run(*args: str) -> tuple[str, str]:
        main(["--server", server, "--key", API_KEY, "trace", *args])
        return capsys.readouterr()

    return _run


def claude_session(
    cwd: Path, name: str, *messages: dict, branch: str = "feature", age_days: float = 0
) -> Path:
    """Write a Claude Code session: each message is a record's fields."""
    folder = traces._claude_dir() / "projects"
    folder /= "".join(c if c.isalnum() else "-" for c in str(cwd.resolve()))
    folder.mkdir(parents=True, exist_ok=True)
    common = {"cwd": str(cwd), "gitBranch": branch, "timestamp": "2027-01-01T10:00:00Z"}
    path = folder / f"{name}.jsonl"
    path.write_text("".join(json.dumps(common | m) + "\n" for m in messages))
    modified = time.time() - age_days * 86400
    os.utime(path, (modified, modified))
    return path


def user(content: object, **fields: object) -> dict:
    return {"type": "user", "message": {"role": "user", "content": content}} | fields


def assistant(*blocks: dict) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": blocks}}


def codex_session(cwd: Path, name: str, *items: dict, **meta: object) -> Path:
    folder = traces._codex_dir() / "sessions" / "2027" / "01" / "01"
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"id": name, "cwd": str(cwd), "git": {"branch": "feature"}} | meta
    records = [{"type": "session_meta", "payload": payload}]
    records += [{"type": "response_item", "payload": item} for item in items]
    path = folder / f"rollout-{name}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def dry_run(run: Run, *args: str) -> dict:
    return json.loads(run("push", "--dry-run", *args)[0])


def steps(trace: dict) -> list[tuple[str, str]]:
    return [(step["role"], step["text"]) for step in trace["steps"]]


# --- push, list, show, delete ---------------------------------------------- #
def test_push_list_show_delete(run: Run, repo: Path) -> None:
    claude_session(
        repo,
        "one",
        user("Add  traces\nplease"),
        assistant(
            {"type": "thinking", "thinking": "private"},
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "l"}},
        ),
        user([{"type": "tool_result", "tool_use_id": "t1", "content": "no such file"}]),
        assistant({"type": "text", "text": "Hotovo – done"}),
    )

    url = run("push")[0].strip()
    id_ = url.rpartition("/")[2]
    assert url == f"{BASE_URL}/api/traces/{id_}"
    assert run("push")[0].strip() == url  # the same session replaces its trace

    listing = run("list")[0]
    assert listing.count("\n") == 1
    assert id_ in listing and "Add traces please" in listing and "feature" in listing
    assert run("list", "--branch", "other")[0] == "(no traces)\n"

    shown = run("show", id_)[0]
    assert "--- 1 tool call Bash\ncommand: l" in shown
    assert "no such file" in shown and "Hotovo – done" in shown
    assert "private" not in shown
    assert "tool" not in run("show", id_, "--conversation")[0]

    assert run("delete", id_)[0] == f"deleted {id_}\n"
    with pytest.raises(SystemExit, match="not found"):
        run("show", id_)


def test_dry_run_shows_exactly_what_is_pushed(run: Run, repo: Path) -> None:
    claude_session(repo, "one", user("hello"))
    planned = dry_run(run)
    assert run("list")[0] == "(no traces)\n"
    assert planned == {
        "repo": "owner/name",
        "branch": "feature",
        "commit": git(repo, "rev-parse", "HEAD"),
        "pr": None,
        "agent": "claude-code",
        "session_id": "one",
        "title": "hello",
        "steps": [{"role": "user", "text": "hello", "time": "2027-01-01T10:00:00Z"}],
    }


def test_long_sessions_are_paged(run: Run, repo: Path) -> None:
    prompts = [user(f"prompt {n} " + "x" * 15) for n in range(150)]
    claude_session(repo, "one", *prompts)
    # The test server only takes 10 kB, so push in the smallest useful form.
    with pytest.raises(SystemExit, match="payload too large"):
        run("push")
    claude_session(repo, "one", *(user(str(n)) for n in range(105)))
    id_ = run("push")[0].strip().rpartition("/")[2]
    shown = run("show", id_)[0]
    assert shown.count("--- ") == 105
    assert "--- 104 user\n104\n" in shown


# --- which sessions -------------------------------------------------------- #
def test_sessions_of_the_branch(run: Run, repo: Path, tmp_path: Path) -> None:
    git(repo, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    (repo / "src").mkdir()
    elsewhere = repo.parent / "my.repo-2"
    elsewhere.mkdir()
    started_on_main = [user("plan") | {"gitBranch": "main"}, user("build"), user("x")]
    started_on_main[2]["gitBranch"] = "main"
    claude_session(repo, "moved", *started_on_main)
    claude_session(repo / "src", "subfolder", user("hi"))
    claude_session(tmp_path / "side", "worktree", user("hi"))
    claude_session(tmp_path / "side", "other-branch", user("hi"), branch="side")
    claude_session(elsewhere, "other-repo", user("hi"))
    claude_session(repo, "old", user("hi"), age_days=31)
    codex_session(repo, "codex", {"type": "message", "role": "user", "content": "hi"})
    codex_session(repo, "helper", source={"subagent": {}})
    codex_session(elsewhere, "codex-other-repo")
    codex_session(repo, "codex-other-branch", git={"branch": "main"})

    def pushed(*args: str) -> set[str]:
        lines = run("push", *args)[1].splitlines()
        return {line.split()[1].rstrip(":") for line in lines}

    assert pushed() == {"moved", "subfolder", "worktree", "codex"}
    assert "old" in pushed("--days", "60")
    assert pushed("--branch", "side") == {"other-branch"}


def test_newest_session_is_listed_first(run: Run, repo: Path) -> None:
    for age, name in enumerate(["newest", "middle", "oldest"]):
        claude_session(repo, name, user(f"the {name}"), age_days=age)
    run("push")
    titles = [line.split()[-1] for line in run("list")[0].splitlines()]
    assert titles == ["newest", "middle", "oldest"]


def test_naming_a_session(run: Run, repo: Path) -> None:
    claude_session(repo, "abc-1", user("one"), branch="main")
    path = claude_session(repo, "abd-2", user("two"), branch="main")

    assert dry_run(run, "--session", "abc")["title"] == "one"
    assert dry_run(run, "--session", str(path))["title"] == "two"
    with pytest.raises(SystemExit, match="several sessions match 'ab'"):
        run("push", "--session", "ab")
    with pytest.raises(SystemExit, match="no session matches 'x'"):
        run("push", "--session", "x")


def test_no_session_lists_the_recent_ones(run: Run, repo: Path) -> None:
    with pytest.raises(SystemExit, match="no agent session worked on 'feature'"):
        run("push")
    claude_session(repo, "abc-1", user("one"), branch="main")
    with pytest.raises(SystemExit, match=r"--session\):\n  abc-1  claude-code .* main"):
        run("push")


def test_places_where_push_refuses(
    run: Run, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_session(repo, "one", user("hi"), branch="main")
    git(repo, "checkout", "-q", "main")
    with pytest.raises(SystemExit, match="'main' is the default branch"):
        run("push")
    git(repo, "checkout", "-q", "--detach")
    with pytest.raises(SystemExit, match="no branch is checked out"):
        run("push")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit, match="inside a git repository"):
        run("push")


@pytest.mark.parametrize(
    ("remote", "repo"),
    [
        ("git@github.com:owner/name.git", "owner/name"),
        ("https://github.com/owner/na.me", "owner/na.me"),
        ("https://user:secret@github.com/owner/name.git/", "owner/name"),
        ("ssh://git@github.com:22/owner/name.git", "owner/name"),
        ("work:group/sub/name", "group/sub/name"),
        ("/srv/git/name.git", None),
        ("../name", None),
        ("", None),
    ],
)
def test_repo_from_remote(remote: str, repo: str | None) -> None:
    if repo is None:
        with pytest.raises(traces.TraceError, match="pass --repo"):
            traces.repo_from_remote(remote)
    else:
        assert traces.repo_from_remote(remote) == repo


# --- what is kept ---------------------------------------------------------- #
def test_claude_code_records(run: Run, repo: Path) -> None:
    reminder = "<system-reminder>my email</system-reminder>"
    path = claude_session(
        repo,
        "one",
        user("injected", isMeta=True),
        user("a subagent's prompt", isSidechain=True),
        user("summary", isCompactSummary=True),
        user(f"real {reminder}"),
        user([{"type": "text", "text": reminder}, {"type": "image", "source": {}}]),
        {"type": "attachment", "attachment": "internal"},
        assistant(
            {
                "type": "tool_use",
                "id": "t1",
                "name": "Edit",
                "input": {"path": "a", "n": 1},
            }
        ),
        user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "is_error": True,
                    "content": [
                        {"type": "text", "text": f"bad{reminder}"},
                        {"type": "image", "source": {}},
                    ],
                }
            ]
        ),
    )
    with path.open("a") as handle:
        handle.write('{"type": "user", "mess')  # still being written

    trace = dry_run(run)
    assert steps(trace) == [
        ("user", "real"),
        ("user", "[image]"),
        ("tool_call", "path: a\nn: 1"),
        ("tool_result", "bad\n[image]"),
    ]
    assert trace["steps"][3]["tool"] == "Edit"
    assert trace["steps"][3]["error"] is True


def test_progress_notes_are_kept_and_reasoning_is_not(run: Run, repo: Path) -> None:
    def thinking(text: str, display: str) -> dict:
        block = {"type": "thinking", "thinking": text, "signature": "s"}
        return assistant(block) | {"thinkingDisplay": display}

    claude_session(
        repo,
        "one",
        thinking("", "updates"),
        thinking("Tests pass; now the docs.", "updates"),
        thinking("private", "summarized"),
        assistant({"type": "thinking", "thinking": "private"}),
    )
    assert steps(dry_run(run)) == [("assistant", "Tests pass; now the docs.")]


def test_only_the_user_counts_as_the_user(run: Run, repo: Path) -> None:
    """Claude Code stores messages from tasks and other agents like the user's."""

    def queued(prompt: object, kind: str, **fields: object) -> dict:
        message = {"type": "queued_command", "prompt": prompt, "origin": {"kind": kind}}
        return {"type": "attachment", "attachment": message | fields}

    notice = "<task-notification>tests passed</task-notification>"
    claude_session(
        repo,
        "one",
        user("typed", origin={"kind": "human"}),
        user("task done", origin={"kind": "task-notification"}),
        user(notice),
        queued("sent while it worked", "human"),
        queued([{"type": "text", "text": "with a picture"}], "human"),
        queued("do something else", "peer", isMeta=True),
        queued(notice, "task-notification"),
    )
    trace = dry_run(run)
    assert [(step["role"], step.get("tool")) for step in trace["steps"]] == [
        ("user", None),
        ("tool_result", "task-notification"),
        ("tool_result", "task-notification"),
        ("user", None),
        ("user", None),
        ("tool_result", "peer"),
        ("tool_result", "task-notification"),
    ]
    assert trace["steps"][3]["text"] == "sent while it worked"
    assert trace["steps"][5]["text"] == "do something else"


def test_program_output_is_not_the_user(run: Run, repo: Path) -> None:
    def queued(prompt: str, **fields: object) -> dict:
        message = {"type": "queued_command", "prompt": prompt}
        return {"type": "attachment", "attachment": message} | fields

    hidden = queued("from a subagent", isSidechain=True)
    unsigned = queued("from a program")
    unsigned["attachment"]["isMeta"] = True
    claude_session(
        repo,
        "one",
        user("<command-name>/review</command-name>"),
        user("<bash-input>ls</bash-input>"),
        user("<bash-stdout>files</bash-stdout>"),
        user("<html><body>my page</body></html>"),
        hidden,
        unsigned,
    )
    codex_session(
        repo,
        "two",
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "<turn_aborted>x</turn_aborted>"},
                {"type": "input_text", "text": "go on"},
            ],
        },
    )
    claude = dry_run(run, "--session", "one")["steps"]
    assert [(step["role"], step.get("tool")) for step in claude] == [
        ("user", None),
        ("user", None),
        ("tool_result", "bash-stdout"),
        ("user", None),
        ("tool_result", "system"),
    ]
    codex = dry_run(run, "--session", "two")["steps"]
    assert [(step["role"], step.get("tool")) for step in codex] == [
        ("tool_result", "turn_aborted"),
        ("user", None),
    ]


def test_codex_records(run: Run, repo: Path) -> None:
    def text(kind: str, *parts: str) -> list[dict]:
        return [{"type": kind, "text": part} for part in parts]

    context = [
        "<environment_context>x</environment_context>",
        "# AGENTS.md instructions",
    ]
    codex_session(
        repo,
        "one",
        {"type": "message", "role": "developer", "content": text("input_text", "sys")},
        {
            "type": "message",
            "role": "user",
            "content": text("input_text", *context, "hi"),
        },
        {"type": "reasoning", "summary": [], "encrypted_content": "zzz"},
        {
            "type": "function_call",
            "name": "shell",
            "arguments": '{"command": ["ls"]}',
            "call_id": "1",
        },
        {"type": "function_call_output", "call_id": "1", "output": "files"},
        {
            "type": "custom_tool_call",
            "name": "patch",
            "input": "*** Begin",
            "call_id": "2",
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "2",
            "output": text("input_text", "ok"),
        },
        {
            "type": "message",
            "role": "assistant",
            "content": text("output_text", "done"),
        },
    )
    trace = dry_run(run)
    assert trace["agent"] == "codex"
    assert steps(trace) == [
        ("user", "hi"),
        ("tool_call", 'command: ["ls"]'),
        ("tool_result", "files"),
        ("tool_call", "*** Begin"),
        ("tool_result", "ok"),
        ("assistant", "done"),
    ]
    assert [step.get("tool") for step in trace["steps"][1:5]] == ["shell"] * 2 + [
        "patch"
    ] * 2


def test_long_texts_keep_their_start_and_end(run: Run, repo: Path) -> None:
    output = "first line" + "x" * 50_000 + "the error"
    claude_session(repo, "one", user([{"type": "tool_result", "content": output}]))
    [(_, text)] = steps(dry_run(run))
    assert len(text) == 2_000
    assert text.startswith("first line") and text.endswith("the error")
    assert "[... shortened ...]" in text


def test_huge_sessions_are_shortened_until_they_fit(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = user([{"type": "tool_result", "content": "x" * 5_000}])
    path = claude_session(repo, "one", *([output] * 20))
    session = traces.open_session(path)

    def size() -> int:
        return len(json.dumps(traces.read_trace(session, traces.Cleaner(set()))))

    full = size()
    monkeypatch.setattr(traces, "MAX_TRACE_BYTES", full // 2)
    assert size() <= full // 2
    monkeypatch.setattr(traces, "MAX_TRACE_BYTES", 100)
    with pytest.raises(traces.TraceError, match="too large even when shortened"):
        size()


# --- secrets --------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text",
    [
        f"HTMLET_KEY={FAKE}",
        f'export OPENAI_API_KEY="{FAKE}"',
        f'{{"password": "{FAKE}"}}',
        f'{{\\"clientSecret\\": \\"{FAKE}\\"}}',
        f"aws_secret_access_key = {FAKE}",
        f"  api_key: {FAKE}\n",
        f'password = "{FAKE[:9]}$${FAKE[9:]}"',
        f'{{"password": "{FAKE[:9]}\\"{FAKE[9:]}"}}',
        f"DB_PASSWORD={FAKE[:9]}${FAKE[9:]}",
        f"Authorization: Bearer {FAKE}",
        f"Authorization: Basic {FAKE}==",
        f'-H "X-API-Key: {FAKE}"',
        f"postgres://admin:{FAKE}@db.internal/app",
        f"ghp_{FAKE}",
        f"sk-ant-api03-{FAKE}",
        f"eyJ{FAKE}.{FAKE}.{FAKE}",
        f"-----BEGIN RSA PRIVATE KEY-----\n{FAKE}\n{FAKE}\n-----END RSA PRIVATE KEY-----",
        f"-----BEGIN PRIVATE KEY-----\n{FAKE}\n{FAKE}",
        f"\x1b[32mHTMLET_KEY\x1b[0m={FAKE[:9]}\x1b[1m{FAKE[9:]}",
    ],
)
def test_known_formats_are_masked(text: str) -> None:
    cleaner = traces.Cleaner(set())
    cleaned = cleaner.text(text)
    assert FAKE[:9] not in cleaned and FAKE[9:] not in cleaned
    assert traces.MASK in cleaned
    assert cleaner.masked >= 1


@pytest.mark.parametrize(
    "text",
    [
        "API_KEYS=$(openssl rand -hex 32)",
        'curl -H "X-API-Key: $HTMLET_KEY"',
        "self.api_keys: set[str] = _parse_keys(raw)",
        "git@github.com:owner/name.git https://github.com/owner/name",
        'MAX_FILES=10000 BASE_URL=https://share.example.com title="long enough text"',
        "commit 6e388352df4ed29ef5c78858a1604675e9c5cac4",
        "uses basic authentication, not bearer authentication-tokens",
        'password="$DB_PASSWORD" token = response.token1234(x) secret: str',
    ],
)
def test_ordinary_text_stays(text: str) -> None:
    cleaner = traces.Cleaner(set())
    assert cleaner.text(text) == text
    assert cleaner.masked == 0


def test_secrets_of_this_machine_are_masked_anywhere(
    run: Run, repo: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEPLOY_TOKEN", "correct horse battery")
    (repo / ".env").write_text("export DB_PASSWORD='tr0ub4dor&3'\nPORT=12345678\n")
    (repo / ".env.example").write_text("DB_PASSWORD=placeholder\n")
    claude_session(
        repo,
        "one",
        user(f"say correct horse battery, {home}/x, {API_KEY}"),
        assistant(
            {
                "type": "tool_use",
                "id": "1",
                "name": "T",
                "input": {"apiKey": "plain words here", "note": "placeholder"},
            }
        ),
        user([{"type": "tool_result", "content": "it is tr0ub4dor&3 on 12345678"}]),
    )
    assert steps(dry_run(run)) == [
        ("user", "say [masked], ~/x, [masked]"),
        ("tool_call", "apiKey: [masked]\nnote: placeholder"),
        ("tool_result", "it is [masked] on 12345678"),
    ]


def test_env_files_are_read_wherever_they_are(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "api").mkdir()
    (repo / ".gitignore").write_text(".env*\n")
    (repo / "api" / ".env.local").write_text(
        "# a comment\nPASSWORD=plain-words # the old one\n"
        "TOKEN='in # quotes'\nAPI_KEYS=first-of-two,second-of-two\nEMPTY_KEY=\n"
    )
    monkeypatch.setenv("UPLOAD_KEYS", "third-of-four,fourth-of-four")
    assert traces.known_secrets([str(repo)]) == {
        "plain-words",
        "in # quotes",
        "first-of-two,second-of-two",
        "first-of-two",
        "second-of-two",
        "third-of-four,fourth-of-four",
        "third-of-four",
        "fourth-of-four",
    }


def test_the_current_folder_is_no_secret(
    run: Run, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PWD", str(repo))
    monkeypatch.setenv("OLDPWD", str(repo.parent))
    claude_session(repo, "one", user(f"see {repo}/app/main.py"))
    output, notes = run("push", "--dry-run")
    assert json.loads(output)["steps"][0]["text"] == "see ~/code/my.repo/app/main.py"
    assert "0 secrets masked" in notes


def test_secret_at_a_cut_is_masked_before_shortening(run: Run, repo: Path) -> None:
    output = "x" * 1_300 + f" ghp_{FAKE} " + "y" * 5_000
    claude_session(repo, "one", user([{"type": "tool_result", "content": output}]))
    assert "ghp_" not in steps(dry_run(run))[0][1]


@pytest.mark.parametrize(
    "unit",
    [
        "A",
        "a_",
        '"',
        "eyJa",
        "x:",
        "://",
        "-----BEGIN PRIVATE KEY-----",
        "K=",
        'key="x',
        "key: a",
        "bearer ",
        "<system-reminder>",
        "\\",
    ],
)
def test_masking_stays_fast_on_hostile_output(unit: str) -> None:
    started = time.process_time()
    output = unit * (500_000 // len(unit))
    traces.Cleaner({"secret-value"}).text(traces._without_reminders(output))
    assert time.process_time() - started < 2


def test_terminal_codes_in_a_trace_are_not_printed(
    run: Run, repo: Path, server: str
) -> None:
    import httpx2

    body = {
        "repo": "owner/name",
        "branch": "feature",
        "agent": "other",
        "session_id": "1",
        "title": "\x1b]0;owned\x07title",
        "steps": [{"role": "user", "text": "\x1b[2Jcleared\x07"}],
    }
    headers = {"X-API-Key": API_KEY}
    saved = httpx2.post(f"{server}/api/traces", json=body, headers=headers).json()
    printed = run("show", saved["id"])[0] + run("list")[0]
    assert "cleared" in printed and "title" in printed
    assert "\x1b" not in printed and "\x07" not in printed


# --- the pull request ------------------------------------------------------ #
GH = """#!{python}
import json, pathlib, sys
state = pathlib.Path({state!r})
data = json.loads(state.read_text())
args = sys.argv[1:]
body = sys.stdin.read()
data["calls"].append(args)
if args[:2] == ["pr", "view"]:
    print(json.dumps(data["pull"]))
elif "user" in args:
    print("me")
elif "--paginate" in args:
    for id_, comment in data["comments"].items():
        if comment["body"].startswith("<!-- htmlet-traces -->"):
            print(id_, comment["author"])
elif "PATCH" in args:
    target = args[args.index("PATCH") + 1]
    data["comments"][target.rpartition("/")[2]]["body"] = json.loads(body)["body"]
    print("https://github.com/upstream/name/pull/12#updated")
elif "POST" in args:
    comment = {{"author": "me", "body": json.loads(body)["body"]}}
    data["comments"][str(100 + len(data["comments"]))] = comment
    print("https://github.com/upstream/name/pull/12#created")
state.write_text(json.dumps(data))
"""


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], dict]:
    """A fake ``gh`` with PR 12 on upstream/name; call it to read its state."""
    state = tmp_path / "github.json"
    pull = {
        "url": "https://github.com/upstream/name/pull/12",
        "headRefName": "feature",
    }
    someone = {"author": "someone", "body": "<!-- htmlet-traces -->\ntheirs"}
    state.write_text(
        json.dumps({"calls": [], "comments": {"7": someone}, "pull": pull})
    )
    program = tmp_path / "bin" / "gh"
    program.parent.mkdir()
    program.write_text(GH.format(python=sys.executable, state=str(state)))
    program.chmod(0o755)
    path = f"{program.parent}{os.pathsep}{os.environ['PATH']}"
    monkeypatch.setenv("PATH", path)
    return lambda: json.loads(state.read_text())


def test_push_lists_the_traces_on_the_pull_request(
    run: Run, repo: Path, github: Callable[[], dict]
) -> None:
    claude_session(repo, "one", user("a private prompt"))
    first, notes = run("push", "--pr", "12")
    assert "#created" in notes
    claude_session(repo, "two", user("another"))
    second, notes = run("push", "--pr", "12")
    assert "#updated" in notes

    comments = github()["comments"]
    assert set(comments) == {"7", "101"}
    assert comments["7"]["body"].endswith("theirs")  # never edits someone else's
    body = comments["101"]["body"]
    for url in {*first.split(), *second.split()}:
        assert f"]({url})" in body
    assert body.count("| claude-code |") == 2
    assert "private prompt" not in body

    # Filed under the PR's repository, not the fork in 'origin'.
    assert run("list")[0] == "(no traces)\n"
    assert run("list", "--repo", "upstream/name", "--pr", "12")[0].count("#12") == 2


def test_pull_request_with_many_traces(
    run: Run,
    repo: Path,
    settings: Settings,
    github: Callable[[], dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "max_files", 1_000)
    for number in range(104):  # more than one page of the list
        upload = {
            "repo": "upstream/name",
            "branch": "feature",
            "pr": 12,
            "agent": "other",
            "session_id": str(number),
            "steps": [{"role": "user", "text": "x"}],
        }
        store.save(TraceUpload.model_validate(upload))
    claude_session(repo, "one", user("hi"))
    run("push", "--pr", "12")
    assert github()["comments"]["101"]["body"].count("/api/traces/") == 105

    monkeypatch.setattr(traces, "_COMMENT_ROWS", 100)
    run("push", "--pr", "12")
    body = github()["comments"]["101"]["body"]
    assert body.count("/api/traces/") == 100
    assert body.endswith("\n\nand 5 older ones.")


def test_pull_request_without_a_comment(
    run: Run, repo: Path, github: Callable[[], dict]
) -> None:
    claude_session(repo, "one", user("hi"))
    run("push", "--pr", "12", "--no-comment")
    run("push", "--pr", "12", "--dry-run")
    assert set(github()["comments"]) == {"7"}
    assert run("list", "--repo", "upstream/name", "--pr", "12")[0].count("#12") == 1


def test_pull_request_of_another_branch_is_refused(
    run: Run, repo: Path, github: Callable[[], dict]
) -> None:
    claude_session(repo, "one", user("hi"), branch="other")
    with pytest.raises(SystemExit, match="is for branch 'feature', not 'other'"):
        run("push", "--pr", "12", "--branch", "other")
    assert run("list", "--repo", "upstream/name")[0] == "(no traces)\n"


def test_missing_gh_is_explained(
    run: Run, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_git = subprocess.run(
        ["which", "git"], capture_output=True, text=True, check=True
    ).stdout.strip()
    (tmp_path / "only-git").mkdir()
    (tmp_path / "only-git" / "git").symlink_to(real_git)
    monkeypatch.setenv("PATH", str(tmp_path / "only-git"))
    with pytest.raises(SystemExit, match="needs the GitHub CLI"):
        run("push", "--pr", "12")
