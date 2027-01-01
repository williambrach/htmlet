"""Reading request bodies with a limit."""

from __future__ import annotations

from fastapi import HTTPException, Request

# For endpoints that take a key, a password or a name: a large body must not be
# buffered into memory.
SMALL_BODY = 64 * 1024


async def read_body_capped(request: Request, cap: int) -> bytes:
    """Return the body, or answer 413 as soon as it passes ``cap`` bytes."""
    total = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        total += len(chunk)
        if total > cap:
            raise HTTPException(413, f"payload too large (limit {cap} bytes)")
        chunks.append(chunk)
    return b"".join(chunks)
