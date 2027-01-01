# htmlet

A small FastAPI service that hosts single HTML files at public URLs. Uploading needs
an API key; viewing is public unless a page has a password. [README.md](README.md)
covers use and deployment.

## Commands

```bash
uv sync
uv run pytest
uv run ruff check .
uv run ruff format .
uv run ty check
API_KEYS=$(openssl rand -hex 32) uv run fastapi dev    # refuses to start without a real key
```

CI runs only pytest before it builds and pushes the image, so run ruff and ty locally.

## What the code doesn't make obvious

- **Hosting untrusted HTML and JavaScript is the product.** The sandbox CSP in
  `app/config.py` gives each page its own opaque origin. Adding `allow-same-origin`
  to it would let an uploaded page act as the admin when opened on the host they signed
  in on.
- **Settings are read once, at import.** So are the MCP server's auth and allowed
  hosts. Tests patch attributes on `settings`; changing the environment has no effect.
- **MCP tools skip FastAPI dependencies.** `require_auth` doesn't cover `/mcp`;
  `ApiKeyVerifier` does. Parameter checks such as `validate_slug` and the size limit
  have to be called inside each tool.
- **Agent traces are always private.** Trace routes use `require_key` and
  `require_trace_reader`, never `require_auth`, which lets everyone in on an open
  instance. `READ_KEYS` must open nothing else: over MCP, `tool_allowed` closes every
  tool to them unless it has `TRACE_READ_TAG`.
- **A locked page is `{slug}.locked`, not `.html`,** so a release that doesn't know about
  passwords answers 404 instead of serving it.
- **Page cookies are signed with their own key,** derived from the session secret and the
  page's hash. A page cookie is never an admin session, and dies when the password changes.
- **Analytics store nothing about a visitor.** `app/analytics.py` writes only counters to disk.
  Don't store IPs, User-Agents, full referrers or visitor hashes, and don't link counters
  to each other. `utm_source` may need consent, so it keeps its own switch.
- **Only two scrypt calls run at once.** Each needs 16 MiB and the container has 512 MB.
- **New top-level routes** go above the catch-all `/{name}` in `app/main.py`, and their
  name goes in `RESERVED_SLUGS`. Otherwise someone can publish a page under that name
  that nobody can open.
- **API errors are JSON `{"detail": ...}`, including 413.** That's why the upload cap is
  our own code: FastAPI's `max_body_size` answers oversized requests in plain text.

## Keep in sync

- **Python version:** `.python-version` (local and CI) and both `FROM` lines in the
  `Dockerfile`.
- **Dependencies:** the image installs its own short list from the `Dockerfile`, at the
  versions in `uv.lock`. A new runtime dependency goes in `pyproject.toml` and in that list.
- **A new environment variable:** `app/config.py`, `.env.example`, and `environment:` in
  both `docker-compose.yml` and `docs/traefik/docker-compose.yml`. Compose passes only the
  variables listed there.
- **API changes:** the web UI, `client/htmlet.py`, the MCP tools, and
  `skills/htmlet/SKILL.md`, which every instance serves to agents at `/skill.md`.
- **The split page's link format:** `decode()` in `app/templates/split.html` and
  `valid_state()` in `app/split.py` must accept the same links.
- **`publish_split`'s input:** the models in `app/split.py` and the example in
  `skills/htmlet-split/SKILL.md`.
- **Trace size limits:** `MAX_STEP_CHARS` in `app/models.py` and `client/traces.py`.
- **The CLI** (`client/`) uses only the standard library and supports Python 3.8+.
  The tests run it on 3.15 only.
