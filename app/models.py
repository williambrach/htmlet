"""Pydantic response models — the typed contracts for the JSON API.

Declaring these as path-operation return types lets FastAPI validate, document
(in ``/api/docs``), and serialize responses with pydantic-core (in Rust), which
is faster than hand-built ``JSONResponse`` payloads.

Every field here is part of the public wire contract consumed by the browser UI
(``app/static/index.js``), the stdlib CLI client (``client/htmlet.py``) and
MCP clients (the tools in ``app/main.py`` return these models), so do not rename or drop fields, and do not enable ``exclude_unset``/``exclude_none``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field


class UploadResult(BaseModel):
    slug: str
    url: str
    size: int
    created: bool
    protected: bool


class FileRef(BaseModel):
    slug: str
    url: str
    size: int
    protected: bool


class FileEntry(BaseModel):
    slug: str
    url: str
    size: int
    modified: float
    protected: bool
    opens: int | None  # None when the server doesn't count them, or can't read them
    last_opened: str | None  # None for a page that was never opened, too


class FileList(BaseModel):
    total: int
    count: int
    offset: int
    limit: int
    files: list[FileEntry]


class DayStats(BaseModel):
    day: str
    opens: int
    visitors: int


class NameCount(BaseModel):
    """A name taken from visitors' requests, so it can be anything, and its opens."""

    name: str
    opens: int


class PageStats(BaseModel):
    """A page's opens over the last ``days`` UTC days; the ``total`` is all-time."""

    slug: str
    url: str
    total_opens: int
    last_opened: str | None
    days: int
    opens: int
    visitors: int  # somebody who comes back on another day counts again
    daily: list[DayStats]
    referrers: list[NameCount]
    utm_sources: list[NameCount]
    devices: list[NameCount]
    browsers: list[NameCount]
    systems: list[NameCount]


class PagePassword(BaseModel):
    slug: str
    url: str
    protected: bool


class FolderCreate(BaseModel):
    slug: str


class FolderEntry(BaseModel):
    slug: str
    url: str
    pages: list[FileRef]


class FolderList(BaseModel):
    folders: list[FolderEntry]


class FolderInfo(BaseModel):
    """A folder without its pages, which could be too many for a model to read."""

    slug: str
    url: str
    page_count: int


class FolderInfoList(BaseModel):
    total: int
    count: int
    offset: int
    limit: int
    folders: list[FolderInfo]


class DeleteResult(BaseModel):
    deleted: str


class SessionStatus(BaseModel):
    authenticated: bool
    anonymous: bool = False


class OkResult(BaseModel):
    ok: bool = True


# --- agent traces ---------------------------------------------------------- #
# The CLI shortens texts to fit this (see client/traces.py), and a page of a trace is
# a few steps of this size (see app/traces.py).
MAX_STEP_CHARS = 20_000
MAX_STEPS = 50_000

RepoName = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+$", max_length=200)
]


class TraceStep(BaseModel):
    """One prompt, reply, tool call or tool result."""

    role: Literal["user", "assistant", "tool_call", "tool_result"]
    text: Annotated[str, Field(max_length=MAX_STEP_CHARS)]
    tool: Annotated[str | None, Field(max_length=200)] = None
    time: Annotated[str | None, Field(max_length=40)] = None
    error: bool = False


class NumberedStep(TraceStep):
    index: int


class TraceMeta(BaseModel):
    """What a trace belongs to. Repo, branch, agent and session identify it."""

    repo: RepoName
    branch: Annotated[str, Field(min_length=1, max_length=255)]
    commit: Annotated[str | None, Field(pattern=r"^[0-9a-f]{7,64}$")] = None
    pr: Annotated[int | None, Field(ge=1)] = None
    agent: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]
    session_id: Annotated[str, Field(min_length=1, max_length=200)]
    title: Annotated[str, Field(max_length=200)] = ""


class TraceUpload(TraceMeta):
    # Without fail_fast, a body full of bad steps collects millions of errors and needs
    # gigabytes of memory.
    steps: Annotated[
        list[TraceStep], Field(min_length=1, max_length=MAX_STEPS, fail_fast=True)
    ]


class TraceInfo(TraceMeta):
    id: str
    url: str
    step_count: int
    size: int
    modified: float


class TraceList(BaseModel):
    total: int
    count: int
    offset: int
    limit: int
    traces: list[TraceInfo]


class TracePage(BaseModel):
    trace: TraceInfo
    steps: list[NumberedStep]
    next_offset: int | None
