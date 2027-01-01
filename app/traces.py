"""Storage for agent traces: ``{data_dir}/traces/{id}.jsonl``.

The first line describes the trace and each further line is one step, so listing reads
one line per file and a page of steps is read without loading the whole trace.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import storage
from .config import settings
from .models import NumberedStep, TraceMeta, TraceStep, TraceUpload

_ID_RE = re.compile(r"[0-9a-f]{16}")

# A page's steps stop before this many characters of JSON, but there is always one. The
# longest single step (MAX_STEP_CHARS, all escaped) is about 120,000, so a page stays
# under the 150,000 or so that claude.ai takes from a tool.
PAGE_CHARS = 40_000


@dataclass(frozen=True)
class StoredTrace:
    id: str
    meta: TraceMeta
    step_count: int
    size: int
    modified: float


def trace_id(meta: TraceMeta) -> str:
    """Pushing the same session from the same branch again replaces its trace."""
    identity = [meta.repo.lower(), meta.branch, meta.agent, meta.session_id]
    identity_json = json.dumps(identity)
    digest = hashlib.sha256(identity_json.encode()).hexdigest()
    return digest[:16]


def _path_for(id_: str) -> Path | None:
    """The file of a trace, or None if ``id_`` can't be one (e.g. ``../x``)."""
    return _dir() / f"{id_}.jsonl" if _ID_RE.fullmatch(id_) else None


def _dir() -> Path:
    return settings.data_dir / "traces"


def save(upload: TraceUpload) -> StoredTrace:
    """Create or replace a trace.

    A PR number is kept when a later push leaves it out. MAX_FILES limits traces
    separately from pages; raises StorageFull when a new trace would exceed it.
    """
    id_ = trace_id(upload)
    existing = get(id_)
    if existing is None:
        trace_count = sum(1 for _ in _dir().glob("*.jsonl"))
        if trace_count >= settings.max_files:
            raise storage.StorageFull(f"trace limit reached ({settings.max_files})")
    meta = TraceMeta.model_validate(upload.model_dump(exclude={"steps"}))
    if meta.pr is None and existing is not None:
        meta.pr = existing.meta.pr
    header = {**meta.model_dump(), "step_count": len(upload.steps)}
    lines = [json.dumps(header), *(step.model_dump_json() for step in upload.steps)]
    _dir().mkdir(exist_ok=True)
    path = _dir() / f"{id_}.jsonl"
    content = ("\n".join(lines) + "\n").encode("utf-8")
    stat = storage.write_atomic(path, content)
    return StoredTrace(id_, meta, len(upload.steps), stat.st_size, stat.st_mtime)


def _read_header(path: Path) -> StoredTrace | None:
    try:
        with path.open(encoding="utf-8") as handle:
            header = json.loads(handle.readline())
        stat = path.stat()
    except FileNotFoundError:
        return None
    return StoredTrace(
        id=path.stem,
        meta=TraceMeta.model_validate(header),
        step_count=header["step_count"],
        size=stat.st_size,
        modified=stat.st_mtime,
    )


def get(id_: str) -> StoredTrace | None:
    path = _path_for(id_)
    return _read_header(path) if path else None


def find(
    repo: str, pr: int | None = None, branch: str | None = None
) -> list[StoredTrace]:
    """Traces of a repo, newest first.

    With both ``pr`` and ``branch``, a trace matching either one counts: a trace pushed
    before the pull request was opened only knows its branch.
    """

    def matches(meta: TraceMeta) -> bool:
        if meta.repo.lower() != repo.lower():
            return False
        if pr is None and branch is None:
            return True
        same_pr = pr is not None and meta.pr == pr
        same_branch = branch is not None and meta.branch == branch
        return same_pr or same_branch

    stored = (_read_header(path) for path in _dir().glob("*.jsonl"))
    found = [trace for trace in stored if trace and matches(trace.meta)]
    return sorted(found, key=lambda trace: trace.modified, reverse=True)


def _steps(path: Path, offset: int) -> Iterator[NumberedStep]:
    with path.open(encoding="utf-8") as handle:
        next(handle)  # the header
        for index, line in enumerate(handle):
            if index >= offset:
                step = TraceStep.model_validate_json(line)
                yield NumberedStep(index=index, **step.model_dump())


def read_steps(
    id_: str, offset: int = 0, limit: int = 100, conversation_only: bool = False
) -> tuple[list[NumberedStep], int | None] | None:
    """One page of steps and where the next one starts (None at the end).

    Returns None if the trace doesn't exist.
    """
    path = _path_for(id_)
    if path is None:
        return None
    page: list[NumberedStep] = []
    chars = 0
    try:
        for step in _steps(path, offset):
            if conversation_only and step.role not in ("user", "assistant"):
                continue
            chars += len(step.model_dump_json())
            page_is_full = len(page) == limit or chars > PAGE_CHARS
            if page and page_is_full:
                return page, step.index
            page.append(step)
    except FileNotFoundError:
        return None
    return page, None


def delete(id_: str) -> bool:
    path = _path_for(id_)
    if path is None:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
