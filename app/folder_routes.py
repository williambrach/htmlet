"""Protected folder management and public folder page picker."""

from __future__ import annotations

from html import escape
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from . import folders, storage
from .body import SMALL_BODY, read_body_capped
from .config import settings
from .models import DeleteResult, FileRef, FolderCreate, FolderEntry, FolderList
from .security import is_valid_slug, require_auth, validate_slug

api = APIRouter(
    prefix="/api/folders", tags=["folders"], dependencies=[Depends(require_auth)]
)
public = APIRouter()
_TEMPLATE = Path(__file__).parent / "templates" / "folder.html"
_LOCK = '<svg aria-hidden="true"><use href="#i-lock" /></svg>Password'
_NEXT = '<svg aria-hidden="true"><use href="#i-next" /></svg>'


def folder_entry(request: Request, folder: folders.Folder) -> FolderEntry:
    base = settings.base_url or str(request.base_url).rstrip("/")
    pages = []
    for slug in folder.pages:
        page = storage.find_file(slug)
        if page is not None:
            page_ref = FileRef(
                slug=slug,
                url=f"{base}/{slug}",
                size=page.size,
                protected=page.protected,
            )
            pages.append(page_ref)
    return FolderEntry(slug=folder.slug, url=f"{base}/f/{folder.slug}", pages=pages)


def required_folder(slug: str) -> folders.Folder:
    folder = folders.get(slug)
    if folder is None:
        raise HTTPException(404, "folder not found")
    return folder


@api.post(
    "",
    status_code=201,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": FolderCreate.model_json_schema()}
            },
        }
    },
)
async def create_folder(request: Request) -> FolderEntry:
    # Read the body here instead of declaring a model parameter, which FastAPI would
    # buffer in full before checking the API key.
    raw = await read_body_capped(request, SMALL_BODY)
    try:
        slug = FolderCreate.model_validate_json(raw).slug
    except ValidationError:
        raise HTTPException(400, 'body must be JSON: {"slug": "..."}') from None
    return await run_in_threadpool(new_folder, slug, request)


def new_folder(slug: str, request: Request) -> FolderEntry:
    validate_slug(slug)
    if not folders.create(slug):
        raise HTTPException(409, f"folder '{slug}' already exists")
    empty_folder = folders.Folder(slug, [])
    return folder_entry(request, empty_folder)


@api.get("")
def list_folders(request: Request) -> FolderList:
    return FolderList(
        folders=[folder_entry(request, folder) for folder in folders.list_all()]
    )


@api.delete("/{slug}")
def delete_folder(slug: str) -> DeleteResult:
    validate_slug(slug)
    if not folders.delete(slug):
        raise HTTPException(404, "folder not found")
    return DeleteResult(deleted=slug)


@api.put("/{slug}/pages/{page_slug}")
def add_folder_page(slug: str, page_slug: str, request: Request) -> FolderEntry:
    validate_slug(slug)
    validate_slug(page_slug)
    if not storage.exists(page_slug):
        raise HTTPException(404, "page not found")
    if not folders.assign(slug, page_slug):
        raise HTTPException(404, "folder not found")
    # The page may have been deleted since the check above. Its entry must not stay:
    # a later page with this name would appear in the public folder.
    if not storage.exists(page_slug):
        folders.remove_page(page_slug)
        raise HTTPException(404, "page not found")
    return folder_entry(request, required_folder(slug))


@api.delete("/{slug}/pages/{page_slug}")
def remove_folder_page(slug: str, page_slug: str, request: Request) -> FolderEntry:
    validate_slug(slug)
    validate_slug(page_slug)
    if not folders.remove(slug, page_slug):
        raise HTTPException(404, "page not in folder")
    return folder_entry(request, required_folder(slug))


@public.get("/f/{slug}", response_class=HTMLResponse, include_in_schema=False)
def serve_folder(slug: str) -> HTMLResponse:
    if not is_valid_slug(slug):
        raise HTTPException(404, "folder not found")
    folder = required_folder(slug)
    pages = [page for name in folder.pages if (page := storage.find_file(name))]
    items = "".join(
        f'<li><a href="/{escape(page.slug, quote=True)}">'
        f'<span class="name">/{escape(page.slug)}</span>'
        f'<span class="end">{_LOCK if page.protected else ""}{_NEXT}</span></a></li>'
        for page in pages
    )
    if not items:
        items = '<li class="empty">No pages in this folder yet.</li>'
    template = _TEMPLATE.read_text(encoding="utf-8")
    content = (
        template.replace("{{FOLDER}}", escape(slug))
        .replace("{{COUNT}}", f"{len(pages)} page{'' if len(pages) == 1 else 's'}")
        .replace("{{PAGES}}", items)
    )
    return HTMLResponse(
        content,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'"
            ),
        },
    )
