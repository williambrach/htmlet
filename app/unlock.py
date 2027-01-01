"""Unlock form for locked pages and the signed cookie that remembers an unlock."""

from __future__ import annotations

import html
import ipaddress
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

from . import passwords
from .config import settings

UNLOCK_COOKIE = "hs_page"

_TEMPLATE = Path(__file__).parent / "templates" / "unlock.html"

# Left as sent in a query. Spaces, controls, '"', "<", ">" and "#" are encoded.
_QUERY_SAFE = "!$%&'()*+,/:;=?@[\\]^`{|}"


def page_query(request: Request) -> str:
    """The request's query as "?..." or "", safe to put in a header or a URL."""
    query = quote(request.scope["query_string"], safe=_QUERY_SAFE)
    return f"?{query}" if query else ""


def unlock_page(
    slug: str,
    status: int = 401,
    message: str = "",
    retry_after: int = 0,
    query: str = "",
) -> HTMLResponse:
    """The form asking for a page's password. It is first-party, so not sandboxed.

    ``query`` is the page's own, as ``page_query`` gives it.
    """
    nonce = secrets.token_urlsafe(16)
    alert = f'<p class="err" role="alert">{html.escape(message)}</p>' if message else ""
    action_url = f"/api/unlock/{quote(slug, safe='')}{query}"
    values = {
        "slug": html.escape(slug),
        "action": html.escape(action_url),
        "message": alert,
        "nonce": nonce,
    }
    template = _TEMPLATE.read_text(encoding="utf-8")
    # One pass, so a value that looks like a placeholder is left as it is.
    content = re.sub(
        r"\{\{(slug|action|message|nonce)\}\}",
        lambda match: values[match[1]],
        template,
    )
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; "
            f"script-src 'nonce-{nonce}'; "
            f"style-src 'nonce-{nonce}'; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'"
        ),
    }
    if retry_after:
        headers["Retry-After"] = str(retry_after)
    return HTMLResponse(content, status_code=status, headers=headers)


def is_unlocked(request: Request, slug: str, stored: str) -> bool:
    token = request.cookies.get(UNLOCK_COOKIE)
    if not token:
        return False
    return passwords.unlock_token_valid(token, slug, stored, time.time())


def set_unlock_cookie(
    response: Response, request: Request, slug: str, stored: str
) -> None:
    token = passwords.make_unlock_token(slug, stored, time.time())
    response.set_cookie(
        UNLOCK_COOKIE,
        token,
        max_age=settings.session_max_age,
        httponly=True,
        # Not strict, so a link followed from a chat app opens without asking again.
        samesite="lax",
        secure=request.url.scheme == "https",
        path=f"/{slug}",
    )


def client_key(request: Request) -> str:
    """Who to count password attempts against: an IPv4 address or an IPv6 /64."""
    if request.client is None:
        return "unknown"
    host = request.client.host
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv4Address):
        return host
    # A dual-stack socket reports IPv4 clients as ::ffff:a.b.c.d, all in one /64.
    if address.ipv4_mapped:
        return str(address.ipv4_mapped)
    # Rebuilt from the number to drop a zone id ("%en0").
    network = ipaddress.ip_network((int(address), 64), strict=False)
    return str(network)
