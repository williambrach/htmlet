"""Find, clean and describe coding-agent sessions for ``htmlet trace``.

Reads the session files that Claude Code and Codex keep on this machine. Everything
here runs before anything is uploaded: internal records are dropped, long outputs are
shortened and secrets are masked. Standard library only, Python 3.8+.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

# The server rejects longer steps (MAX_STEP_CHARS in app/models.py).
MAX_STEP_CHARS = 20_000
# Stay under the server's default MAX_UPLOAD_BYTES (5 MiB).
MAX_TRACE_BYTES = 4 * 1024 * 1024
# How much to keep of prompts and replies, tool calls, and tool results. A trace that
# is still too large is shortened again with the next row.
LENGTHS = ((MAX_STEP_CHARS, 4_000, 2_000), (8_000, 1_000, 500), (2_000, 300, 100))
SHORTENED = "\n[... shortened ...]\n"


class TraceError(Exception):
    """A problem to show to the user."""


class Session(NamedTuple):
    """A session file on this machine."""

    agent: str
    id: str
    path: Path
    modified: float
    branch: str


# --- git ------------------------------------------------------------------ #
class Checkout(NamedTuple):
    """The repository the user is in, with all its worktrees."""

    roots: list[str]
    branch: str
    default_branch: str
    remote: str


def _git(*args: str) -> str:
    """A git command's output, or an empty string if it fails."""
    try:
        result = subprocess.run(
            ["git", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
    except OSError:
        raise TraceError("git is not installed") from None
    if result.returncode != 0:
        return ""
    return result.stdout.decode("utf-8", "replace").strip()


def read_checkout() -> Checkout:
    worktrees = _git("worktree", "list", "--porcelain")
    roots = [
        os.path.realpath(line[len("worktree ") :])
        for line in worktrees.splitlines()
        if line.startswith("worktree ")
    ]
    if not roots:
        raise TraceError("run this inside a git repository")
    origin_head = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return Checkout(
        roots=roots,
        branch=_git("symbolic-ref", "--short", "HEAD"),
        default_branch=origin_head.partition("/")[2],
        remote=_git("remote", "get-url", "origin"),
    )


def commit_of(branch: str) -> str | None:
    return _git("rev-parse", "--verify", f"refs/heads/{branch}") or None


def repo_from_remote(remote: str) -> str:
    """``owner/name`` from a remote URL. Never returns credentials from it."""
    path = re.sub(r"^[a-z+]+://[^/]*/|^[^/:]+:", "", remote.strip())
    path = re.sub(r"\.git/?$", "", path).strip("/")
    if remote.startswith(("/", ".")) or not re.fullmatch(r"[\w.-]+(/[\w.-]+)+", path):
        raise TraceError("cannot tell the repository from 'origin'; pass --repo")
    return path


# --- GitHub, through the user's gh CLI ------------------------------------- #
class PullRequest(NamedTuple):
    host: str
    repo: str
    number: int
    branch: str


def _gh(*args: str, body: object = None) -> str:
    data = b"" if body is None else json.dumps(body).encode()
    try:
        result = subprocess.run(["gh", *args], input=data, capture_output=True)
    except OSError:
        raise TraceError("--pr needs the GitHub CLI (https://cli.github.com)") from None
    if result.returncode != 0:
        reason = result.stderr.decode("utf-8", "replace").strip()
        raise TraceError(f"gh {args[0]} failed: {reason}")
    return result.stdout.decode("utf-8", "replace").strip()


def find_pull_request(number: int, repo: str | None) -> PullRequest:
    """Look the PR up, so a fork's push is filed under the repository of the PR."""
    where = ["--repo", repo] if repo else []
    reply = _gh("pr", "view", str(number), *where, "--json", "url,headRefName")
    found = json.loads(reply)
    match = re.fullmatch(r"https://([^/]+)/([^/]+/[^/]+)/pull/\d+/?", found["url"])
    if not match:
        raise TraceError(f"unexpected pull request URL: {found['url']}")
    return PullRequest(match[1], match[2], number, found["headRefName"])


_COMMENT_MARK = "<!-- htmlet-traces -->"
_COMMENT_ROWS = 200  # GitHub limits a comment to 65,536 characters


def _comment_body(traces: list[dict]) -> str:
    # Anyone who can see the PR reads this, so it leaves out titles: those are the
    # start of a prompt.
    rows = [
        f"| [`{trace['id']}`]({trace['url']}) | {trace['agent']} "
        f"| {(trace['commit'] or '')[:7]} | {trace['step_count']} |"
        for trace in traces[:_COMMENT_ROWS]
    ]
    if len(traces) > _COMMENT_ROWS:
        rows += ["", f"and {len(traces) - _COMMENT_ROWS} older ones."]
    return "\n".join(
        [
            _COMMENT_MARK,
            "**Agent traces** of the sessions behind this pull request. Reading them "
            "needs an htmlet key: use the `get_trace` MCP tool, "
            "`htmlet trace show <id>`, or the link with an `X-API-Key` header.",
            "",
            "| Trace | Agent | Commit | Steps |",
            "| --- | --- | --- | ---: |",
            *rows,
        ]
    )


def comment_on(pull: PullRequest, traces: list[dict]) -> str:
    """Write the traces into one comment; update the user's earlier one if any."""
    api = ["api", "--hostname", pull.host]
    me = _gh(*api, "user", "--jq", ".login")
    issue = f"repos/{pull.repo}/issues"
    # One line per matching comment: its id and author.
    query = f'.[] | select(.body | startswith("{_COMMENT_MARK}")) | "\\(.id) \\(.user.login)"'
    comments = _gh(*api, "--paginate", f"{issue}/{pull.number}/comments", "--jq", query)
    ids_and_authors = [line.split() for line in comments.splitlines()]
    mine = [fields[0] for fields in ids_and_authors if fields[1] == me]
    target = (
        ["--method", "PATCH", f"{issue}/comments/{mine[0]}"]
        if mine
        else ["--method", "POST", f"{issue}/{pull.number}/comments"]
    )
    body = {"body": _comment_body(traces)}
    return _gh(*api, *target, "--input", "-", "--jq", ".html_url", body=body)


# --- finding sessions ------------------------------------------------------ #
def _claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _codex_dir() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _inside(folder: object, roots: list[str]) -> bool:
    if not isinstance(folder, str) or not folder:
        return False
    real = os.path.realpath(folder)
    return any(real == root or real.startswith(root + os.sep) for root in roots)


def _records(path: Path) -> Iterator[dict]:
    """The JSON objects in a session file. Skips a line that is still being written."""
    with path.open("rb") as handle:
        for line in handle:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def _claude_places(path: Path) -> Iterator[tuple[object, str]]:
    """Each folder and branch that a Claude Code session worked in, in order."""
    last = None
    for record in _records(path):
        if record.get("type") in ("user", "assistant"):
            place = (record.get("cwd"), str(record.get("gitBranch") or ""))
            if place != last:
                yield place
            last = place


def _codex_meta(path: Path) -> dict:
    for record in _records(path):
        payload = record.get("payload")
        if record.get("type") == "session_meta" and isinstance(payload, dict):
            return payload
        break
    return {}


def _claude_sessions(roots: list[str], branch: str, since: float) -> Iterator[Session]:
    # Claude Code names a project folder after the path it was started in.
    names = [re.sub(r"[^A-Za-z0-9]", "-", root) for root in roots]
    for folder in sorted((_claude_dir() / "projects").glob("*")):
        if not any(folder.name == n or folder.name.startswith(n + "-") for n in names):
            continue
        for path in folder.glob("*.jsonl"):
            modified = path.stat().st_mtime
            if modified < since:
                continue
            found = None
            for cwd, seen in _claude_places(path):
                if _inside(cwd, roots):
                    found = seen
                    if seen == branch:
                        break
            if found is not None:
                yield Session("claude-code", path.stem, path, modified, found)


def _codex_sessions(roots: list[str], since: float) -> Iterator[Session]:
    for path in (_codex_dir() / "sessions").glob("*/*/*/*.jsonl"):
        modified = path.stat().st_mtime
        if modified < since:
            continue
        meta = _codex_meta(path)
        # Subagents have their own files; their result is in the main session.
        is_subagent = isinstance(meta.get("source"), dict)
        if is_subagent or not _inside(meta.get("cwd"), roots):
            continue
        session_id = str(meta.get("id") or path.stem)
        git = meta.get("git")
        branch = git.get("branch") if isinstance(git, dict) else None
        yield Session("codex", session_id, path, modified, str(branch or ""))


def find_sessions(roots: list[str], branch: str, days: float) -> list[Session]:
    """This repository's recent sessions, newest first.

    ``Session.branch`` is ``branch`` if the session worked on it at any point.
    """
    since = time.time() - days * 86400
    found = [*_claude_sessions(roots, branch, since), *_codex_sessions(roots, since)]
    return sorted(found, key=lambda session: session.modified, reverse=True)


def open_session(path: Path) -> Session:
    """A session file the user named, whichever agent wrote it."""
    modified = path.stat().st_mtime
    meta = _codex_meta(path)
    if meta:
        session_id = str(meta.get("id") or path.stem)
        return Session("codex", session_id, path, modified, "")
    return Session("claude-code", path.stem, path, modified, "")


# --- masking secrets ------------------------------------------------------- #
MASK = "[masked]"
_SECRET_NAME = re.compile(
    r"(?i)(secret|token|passw(or)?d|passphrase|credential|private_?key|api_?key"
    r"|access_?key|(^|_)(key|keys|pwd|pass|dsn|auth)$)"
)
# Every repetition is bounded so a huge line of output can't make these slow.
_PATTERNS = [
    re.compile(pattern)
    for pattern in (
        r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----(?:(?!-----BEGIN)[\s\S]){0,20000}?"
        r"-----END [A-Z ]{0,40}PRIVATE KEY-----",
        # The same, cut off before its last line.
        r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----"
        r"(?:(?:\\n|\s){1,4}[A-Za-z0-9+/=]{16,200}){1,400}",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\bgh[pousr]_[A-Za-z0-9]{20,255}",
        r"\bgithub_pat_[A-Za-z0-9_]{20,255}",
        r"\bglpat-[A-Za-z0-9_-]{20,255}",
        r"\bsk-[A-Za-z0-9_-]{20,255}",
        r"\b[srw]h?k_(?:live|test)_[A-Za-z0-9]{16,255}",
        r"\bwhsec_[A-Za-z0-9+/=]{16,255}",
        r"\bxox[a-z]-[A-Za-z0-9-]{10,255}",
        r"\bAIza[A-Za-z0-9_-]{35}",
        r"\b(?:npm|hf|pypi)[_-][A-Za-z0-9_-]{30,255}",
        r"\beyJ[A-Za-z0-9_-]{10,4000}\.[A-Za-z0-9_-]{10,8000}\.[A-Za-z0-9_-]{5,2000}",
        # The value after these, keeping the name so the trace still makes sense.
        # Needs more than small letters, or "basic authentication" would match.
        r"(?<=\b(?i:bearer) )(?=[a-z.-]{0,4000}[A-Z0-9_~+/=])[A-Za-z0-9._~+/=-]{12,4000}",
        r"(?<=\b(?i:basic) )(?=[a-z]{0,4000}[A-Z0-9+/=])[A-Za-z0-9+/]{12,4000}={0,2}",
        r"(?i)(?<=\bx-api-key: )[^\s\"'$<]{8,4000}",
        r"(?<=://)[^\s/:@\"'$]{0,200}:[^\s/@\"'$]{1,500}(?=@)",
    )
]
# A name and its value, where the name decides if the value is a secret. Group 1 is
# everything before the value. Values that only refer to a variable ($KEY, $(cmd)) or
# are a placeholder (<key>) stay.
_ASSIGNMENTS = [
    # name = "value" and "name": "value", up to the same quote, also inside JSON.
    re.compile(
        r"(\b(?P<name>[A-Za-z][A-Za-z0-9_-]{1,80})\\{0,4}[\"']?[ \t]{0,4}[:=][ \t]{0,4}"
        r"(?P<quote>\\{0,4}[\"']))(?!\$[\w{(]+[^\"'\s]{0,200}(?P=quote))"
        r"(?P<value>(?:(?!(?P=quote))(?:\\.|[^\n\\])){8,4000})"
    ),
    # NAME=value in a shell or .env file.
    re.compile(
        r"(\b(?P<name>[A-Z][A-Z0-9_]{1,80})=)(?P<value>[^\s\"'$<(\\][^\s\"']{7,4000})"
    ),
    # name: value and name = value in a config file. Code looks like this too, so the
    # value has to end the line or field and contain a digit.
    re.compile(
        r"(\b(?P<name>[A-Za-z][A-Za-z0-9_-]{1,80})[ \t]{0,4}[:=][ \t]{0,4})"
        r"(?=[A-Za-z+/=_.~!@#%^&*-]{0,4000}[0-9])"
        r"(?P<value>[A-Za-z0-9+/=_.~!@#%^&*-]{8,4000})(?=[\s,;]|$)"
    ),
]


def _names_secret(name: str) -> bool:
    if name in ("PWD", "OLDPWD"):  # the shell's current folder, not a password
        return False
    snake = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).replace("-", "_")
    return bool(_SECRET_NAME.search(snake))


def _env_file_values(path: Path) -> Iterator[str]:
    """The values of the secrets in a .env file."""
    try:
        lines = path.read_text("utf-8", "replace").splitlines()
    except OSError:
        return
    for line in lines:
        name, _, value = line.partition("=")
        value = value.strip()
        bare_name = re.sub(r"^\s*export\s", "", name).strip()
        if not _names_secret(bare_name) or not value:
            continue
        quoted = re.match(r"([\"'])(.*?)\1", value)
        yield quoted[2] if quoted else re.split(r"\s#", value)[0]


def _env_files(root: str) -> Iterator[Path]:
    """The .env files anywhere in a checkout, also those git ignores."""
    listing = _git(
        *("-C", root, "ls-files", "-z", "--cached", "--others"),
        *("--", ":(glob)**/.env", ":(glob)**/.env.*"),
    )
    for name in listing.split("\0"):
        if name and not name.endswith((".example", ".sample", ".template")):
            yield Path(root, name)


def known_secrets(roots: list[str]) -> set[str]:
    """Secrets this machine knows: from the environment and the repo's .env files.

    They are masked wherever they appear, even if nothing marks them as a secret.
    """
    values = [value for name, value in os.environ.items() if _names_secret(name)]
    for root in roots:
        for path in _env_files(root):
            values.extend(_env_file_values(path))
    # A list such as API_KEYS=one,two also holds each key by itself.
    each = {part.strip() for value in values for part in [value, *value.split(",")]}
    return {value for value in each if len(value) >= 8}


class Cleaner:
    """Masks secrets and personal paths. ``masked`` counts the secrets."""

    def __init__(self, secrets: set[str]) -> None:
        self.masked = 0
        self._home = str(Path.home())
        # Longest first, so a secret that contains another is masked whole.
        ordered = sorted(secrets, key=len, reverse=True)
        self._known = (
            re.compile("|".join(re.escape(secret) for secret in ordered))
            if ordered
            else None
        )

    def _mask(self, _: re.Match) -> str:
        self.masked += 1
        return MASK

    def _mask_assignment(self, match: re.Match) -> str:
        if not _names_secret(match["name"]) or match["value"].startswith(MASK):
            return match[0]
        self.masked += 1
        return match[1] + MASK

    def text(self, text: str) -> str:
        text = printable(text)  # first, so stray codes can't split up a secret
        if self._known:
            text = self._known.sub(self._mask, text)
        for pattern in _PATTERNS:
            text = pattern.sub(self._mask, text)
        for pattern in _ASSIGNMENTS:
            text = pattern.sub(self._mask_assignment, text)
        if len(self._home) > 1:
            text = text.replace(self._home, "~")
        return text

    def value(self, value: Any, name: str = "") -> Any:  # noqa: ANN401
        """Clean the strings in a tool's input, using the field names as a hint."""
        if isinstance(value, str):
            if len(value) >= 8 and _names_secret(name):
                self.masked += 1
                return MASK
            return self.text(value)
        if isinstance(value, dict):
            return {str(k): self.value(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.value(item, name) for item in value]
        return value


def printable(text: str) -> str:
    """Drop terminal escape codes, control characters and broken surrogates."""
    text = re.sub(r"\x1b\[[0-9;?]{0,20}[A-Za-z]", "", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)
    return text.encode("utf-8", "replace").decode("utf-8")


def shorten(text: str, limit: int) -> str:
    """Keep the start and the end, where commands and errors usually are."""
    if len(text) <= limit:
        return text
    keep = max(limit - len(SHORTENED), 0)
    tail = keep // 3
    start_text = text[: keep - tail]
    end_text = text[-tail:] if tail else ""
    return start_text + SHORTENED + end_text


# --- reading sessions ------------------------------------------------------ #
# Context that the agents' programs add to the user's messages; not worth keeping.
_INJECTED = re.compile(
    r"\s*(?:# AGENTS\.md instructions|<(?:environment_context|user_instructions"
    r"|guardian_tool_descriptions|local-command-stdout|local-command-caveat)>)"
)
# Programs also send their own messages as the user, wrapped in a tag like these. The
# few that hold the user's own words are listed below.
_WRAPPED = re.compile(r"\s*<([a-z]+(?:[-_][a-z]+)+)>")
_USER_TAGS = (
    "command-name",
    "command-message",
    "command-args",
    "bash-input",
    "send_user_message_question_reply",
)


def _without_reminders(text: str) -> str:
    """Cut out <system-reminder> blocks, in one pass however many are left open."""
    kept = []
    position = 0
    while True:
        start = text.find("<system-reminder>", position)
        end = text.find("</system-reminder>", start) if start >= 0 else -1
        if end < 0:
            return "".join(kept) + text[position:]
        kept.append(text[position:start])
        position = end + len("</system-reminder>")


def _joined(content: object) -> str:
    """The text of a message or tool result; images become a note."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    blocks = content if isinstance(content, list) else []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
        elif "image" in str(block.get("type")):
            parts.append("[image]")
    return "\n".join(parts)


def _sender(message: dict, text: str) -> str:
    """Who wrote a message that is stored as the user's: "human", or what did.

    Notices from background tasks, output of programs and messages from other agents
    look the same as the user's own, and a reviewer must not take them for what the
    user asked.
    """
    origin = message.get("origin")
    kind = origin.get("kind") if isinstance(origin, dict) else origin
    if isinstance(kind, str) and kind != "human":
        return kind
    tag = _WRAPPED.match(text)
    if tag and tag[1] not in _USER_TAGS:
        return tag[1]
    return "system" if message.get("isMeta") else "human"


def _user_steps(
    message: dict, content: object, when: object, cleaner: Cleaner
) -> Iterator[dict]:
    """What the user wrote, without the context their agent added."""
    written = []
    blocks = content if isinstance(content, list) else [{"text": content}]
    for block in blocks:
        raw_text = _joined([block])
        text = _without_reminders(raw_text).strip()
        if not text or _INJECTED.match(text):
            continue
        sender = _sender(message, text)
        if sender == "human":
            written.append(text)
        else:
            yield _step("tool_result", cleaner.text(text), when, tool=sender[:200])
    if written:
        prompt = cleaner.text("\n".join(written))
        yield _step("user", prompt, when)


def _call_text(arguments: object, cleaner: Cleaner) -> str:
    """A tool's input as ``name: value`` lines, which read better than JSON."""
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments)
        except ValueError:
            return cleaner.text(arguments)
        if not isinstance(parsed, dict):
            return cleaner.text(arguments)
        arguments = parsed
    if not isinstance(arguments, dict):
        return ""
    lines = []
    for name, value in cleaner.value(arguments).items():
        shown = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        )
        lines.append(f"{name}: {shown}")
    return cleaner.text("\n".join(lines))


def _step(role: str, text: str, time_: object, **extra: object) -> dict:
    step = {"role": role, "text": text, **extra}
    if isinstance(time_, str):
        step["time"] = time_[:40]
    return step


def _claude_steps(path: Path, cleaner: Cleaner) -> Iterator[dict]:
    tools: dict[str, str] = {}
    for record in _records(path):
        if any(record.get(f) for f in ("isMeta", "isSidechain", "isCompactSummary")):
            continue
        # A message sent while the agent was working.
        queued = record.get("attachment")
        if isinstance(queued, dict) and queued.get("type") == "queued_command":
            when = record.get("timestamp")
            yield from _user_steps(queued, queued.get("prompt"), when, cleaner)
            continue
        role = record.get("type")
        if role not in ("user", "assistant"):
            continue
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        when = record.get("timestamp")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        blocks = content if isinstance(content, list) else []
        for block in blocks:
            kind = block.get("type") if isinstance(block, dict) else None
            if kind in ("text", "image") and role == "user":
                yield from _user_steps(record, [block], when, cleaner)
            elif kind == "text":
                text = cleaner.text(_joined([block]))
                yield _step(role, text, when)
            elif kind == "thinking" and record.get("thinkingDisplay") == "updates":
                # Progress notes that the user saw. Other reasoning is left out.
                progress_note = str(block.get("thinking") or "")
                yield _step(role, cleaner.text(progress_note), when)
            elif kind == "tool_use":
                tool = str(block.get("name"))[:200]
                tools[str(block.get("id"))] = tool
                text = _call_text(block.get("input"), cleaner)
                yield _step("tool_call", text, when, tool=tool)
            elif kind == "tool_result":
                raw_text = _joined(block.get("content"))
                text = cleaner.text(_without_reminders(raw_text))
                tool = tools.get(str(block.get("tool_use_id")))
                error = block.get("is_error") is True
                yield _step("tool_result", text, when, tool=tool, error=error)


def _codex_steps(path: Path, cleaner: Cleaner) -> Iterator[dict]:
    tools: dict[str, str] = {}
    for record in _records(path):
        item = record.get("payload")
        if record.get("type") != "response_item" or not isinstance(item, dict):
            continue
        kind = str(item.get("type"))
        when = record.get("timestamp")
        if kind == "message" and item.get("role") == "user":
            yield from _user_steps({}, item.get("content"), when, cleaner)
        elif kind == "message" and item.get("role") == "assistant":
            text = cleaner.text(_joined(item.get("content")))
            yield _step("assistant", text, when)
        elif kind.endswith("_call"):
            tool = str(item.get("name") or kind[: -len("_call")])[:200]
            tools[str(item.get("call_id"))] = tool
            arguments = item.get("arguments") or item.get("input") or item.get("action")
            text = _call_text(arguments, cleaner)
            yield _step("tool_call", text, when, tool=tool)
        elif kind.endswith("_call_output"):
            tool = tools.get(str(item.get("call_id")))
            text = cleaner.text(_joined(item.get("output")))
            yield _step("tool_result", text, when, tool=tool)


def _fit(steps: list[dict], lengths: tuple[int, int, int]) -> list[dict]:
    talk, call, result = lengths
    limits = {"tool_call": call, "tool_result": result}
    return [
        {**step, "text": shorten(step["text"], limits.get(step["role"], talk))}
        for step in steps
    ]


def read_trace(session: Session, cleaner: Cleaner) -> dict:
    """The cleaned session: its title and steps, small enough to upload."""
    read = _claude_steps if session.agent == "claude-code" else _codex_steps
    steps = []
    for step in read(session.path, cleaner):
        if step["text"].strip() or step["role"].startswith("tool_"):
            # Shorten right away: a session file can be hundreds of megabytes.
            steps.extend(_fit([step], LENGTHS[0]))
    prompts = (step["text"] for step in steps if step["role"] == "user")
    first_prompt = next(prompts, "")
    title = " ".join(first_prompt.split())
    for lengths in LENGTHS:
        trace = {"title": title[:120], "steps": _fit(steps, lengths)}
        size = len(json.dumps(trace).encode())
        if size <= MAX_TRACE_BYTES:
            return trace
    raise TraceError(f"session {session.id} is too large even when shortened")
