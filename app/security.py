"""Slug validation, API-key auth, and browser session cookies.

Agent traces (/api/traces and the trace tools) are stricter, see require_key and
require_trace_reader. For everything else in the protected API there are two ways to
authenticate a request:
  - `X-API-Key` / `Authorization: Bearer` header — for the CLI and agents.
    MCP clients use the Bearer form (see ApiKeyVerifier).
  - A signed `hs_session` cookie (set by /api/login) — for the browser UI, so
    the key isn't re-entered on every action. Cookie auth additionally requires
    the `X-HS-Auth: 1` header, which (with SameSite=Strict) blocks CSRF.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Annotated

from fastapi import HTTPException, Request, Security
from fastapi.security import APIKeyHeader
from fastmcp.server.auth import AccessToken, AuthContext, TokenVerifier

from .config import settings

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
RESERVED_SLUGS = frozenset(
    {
        "api",
        "mcp",
        "healthz",
        "health",
        "robots.txt",
        "favicon.ico",
        "favicon.svg",
        "static",
        "f",
    }
)
SLUG_RULE = "must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ and not be a reserved word"

SESSION_COOKIE = "hs_session"

# What an MCP token may do. A READ_KEYS key gets READ_SCOPE, which only opens tools
# tagged TRACE_READ_TAG (see tool_allowed).
FULL_SCOPE = "full"
READ_SCOPE = "traces:read"
TRACE_READ_TAG = "trace-read"


# --- slugs ---------------------------------------------------------------- #
def is_valid_slug(slug: str) -> bool:
    return bool(_SLUG_RE.fullmatch(slug)) and slug not in RESERVED_SLUGS


def validate_slug(slug: str) -> str:
    if not is_valid_slug(slug):
        raise HTTPException(status_code=400, detail=f"invalid slug: {SLUG_RULE}")
    return slug


# --- API key -------------------------------------------------------------- #
def _presented_key(x_api_key: str | None, authorization: str | None) -> str | None:
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def _key_in(key: str, keys: set[str]) -> bool:
    # Compare bytes: compare_digest raises on non-ASCII strings, which would turn a
    # bad key into a 500 instead of a 401.
    presented = key.encode("utf-8", "surrogatepass")
    return bool(key) and any(
        hmac.compare_digest(presented, k.encode("utf-8")) for k in keys
    )


def validate_api_key(key: str) -> bool:
    """Whether ``key`` has full access. READ_KEYS never pass this."""
    return _key_in(key, settings.api_keys)


def validate_read_key(key: str) -> bool:
    return _key_in(key, settings.read_keys)


def _header_key(request: Request) -> str:
    x_api_key = request.headers.get("x-api-key")
    authorization = request.headers.get("authorization")
    return _presented_key(x_api_key, authorization) or ""


def header_key_ok(request: Request) -> bool:
    return validate_api_key(_header_key(request))


class ApiKeyVerifier(TokenVerifier):
    """Guard the MCP server with the same API keys as the HTTP API.

    MCP requests never pass through FastAPI dependencies, so require_auth does not
    cover them; this has to be handed to ``app.mcp(auth=...)``.
    """

    async def verify_token(self, token: str) -> AccessToken | None:
        key = token.strip()
        if validate_api_key(key):
            return AccessToken(token=token, client_id="api-key", scopes=[FULL_SCOPE])
        if validate_read_key(key):
            return AccessToken(token=token, client_id="read-key", scopes=[READ_SCOPE])
        return None


def tool_allowed(ctx: AuthContext) -> bool:
    """Decide which MCP tools a caller sees and can call.

    A read key gets nothing unless the tool is tagged for it, so a new tool is closed
    to read keys by default. Without a token (only possible on an open instance) the
    trace tools are closed, like the trace API.
    """
    is_trace_read = TRACE_READ_TAG in ctx.component.tags
    if ctx.token is None:
        return not is_trace_read
    if FULL_SCOPE in ctx.token.scopes:
        return True
    return READ_SCOPE in ctx.token.scopes and is_trace_read


# --- session cookie ------------------------------------------------------- #
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)  # re-add the '=' padding stripped by _b64e
    return base64.urlsafe_b64decode(text + padding)


def _sign(payload: str) -> str:
    digest = hmac.new(
        settings.session_secret, payload.encode("utf-8"), hashlib.sha256
    ).digest()
    return _b64e(digest)


def make_session_token(now: float) -> str:
    claims = {"iat": int(now)}
    claims_json = json.dumps(claims, separators=(",", ":"))
    payload = _b64e(claims_json.encode("utf-8"))
    signature = _sign(payload)
    return f"{payload}.{signature}"


def verify_session_token(token: str, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    parts = token.split(".", 1)
    if len(parts) != 2:
        return False
    payload, sig = parts
    # Compare bytes: compare_digest raises on non-ASCII strings (see _key_in).
    expected = _sign(payload).encode("ascii")
    if not hmac.compare_digest(sig.encode("utf-8"), expected):
        return False
    try:
        claims = json.loads(_b64d(payload))
        iat = int(claims["iat"])
    except Exception:
        return False
    age = now - iat
    return -300 <= age <= settings.session_max_age  # small clock-skew tolerance


def session_cookie_valid(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    return bool(token) and verify_session_token(token)


def _session_ok(request: Request) -> bool:
    # Cookie auth must carry a custom header. A cross-origin caller (e.g. a
    # sandboxed hosted page) can't set it without a CORS preflight we never
    # grant, which together with SameSite=Strict blocks CSRF.
    if request.headers.get("x-hs-auth") != "1":
        return False
    return session_cookie_valid(request)


# --- the dependency ------------------------------------------------------- #
# Docs-only: registers an "X-API-Key" scheme so /api/docs shows an Authorize
# button and marks the protected routes as secured. auto_error=False means it
# never raises on its own — the real allow/deny decision stays entirely in
# require_auth, which also accepts Authorization: Bearer and the session cookie.
api_key_scheme = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description=(
        "Upload API key. The browser UI may instead authenticate with the "
        "hs_session cookie plus an X-HS-Auth: 1 header."
    ),
)


def require_auth(
    request: Request,
    _key: Annotated[str | None, Security(api_key_scheme)] = None,
) -> None:
    """Allow a request only with a valid API key (header) or session (cookie).

    ``_key`` is intentionally unused — it exists only to attach the OpenAPI
    security scheme to routes that depend on this. The actual key check reads
    from the raw request below so the Bearer and cookie paths still work.
    """
    if settings.allow_anonymous and not settings.api_keys:
        return
    if header_key_ok(request) or _session_ok(request):
        return
    raise _unauthorized()


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="authentication required",
        headers={"WWW-Authenticate": "Bearer"},
    )


# Traces hold source code and command output, so they need a key in the header even on
# an open instance (ALLOW_ANONYMOUS_UPLOAD). Session cookies don't count: the web UI
# has no trace view, and without API_KEYS the cookie secret is a known value.
def require_key(
    request: Request,
    _key: Annotated[str | None, Security(api_key_scheme)] = None,
) -> None:
    """Allow a request only with a full-access API key."""
    if not header_key_ok(request):
        raise _unauthorized()


def require_trace_reader(
    request: Request,
    _key: Annotated[str | None, Security(api_key_scheme)] = None,
) -> None:
    """Allow a request with a full-access key or a read-only one."""
    if not (header_key_ok(request) or validate_read_key(_header_key(request))):
        raise _unauthorized()
