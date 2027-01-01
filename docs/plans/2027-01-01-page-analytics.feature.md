# Page analytics

Status: done in #8. The code map describes the code before that change.

## Goal

Whoever publishes pages on an htmlet instance can see how often each page is opened,
by roughly how many people, and where they came from, without a consent banner. The one
exception is `utm_source`, which may need consent (see Decisions).

## What changes

- **Web UI:** each row in "Your pages" shows its number of opens. Clicking it opens a
  panel with opens per day, visitors, referrers, devices, browsers and systems.
- **API:** `GET /api/files` adds `opens` and `last_opened` to each page. New:
  `GET /api/files/{slug}/stats?days=30`.
- **CLI:** `htmlet list` shows opens; new `htmlet stats <slug> [--days N]`.
- **MCP:** `list_pages` shows opens; new read-only tool `get_page_stats`.
- **Config:** `ANALYTICS` and `ANALYTICS_UTM`, both on by default.
- Visitors notice nothing: no script, no cookie, no change to the page's HTML.

## What is recorded

Only counters, per page and UTC day. Each one stands alone, so the numbers can't be
combined to single somebody out.

| Recorded | How |
|---|---|
| Opens | One per page load |
| Visitors | Different visitors that day, approximate |
| Referrer | Host only, never the full address |
| Device, browser, system | Family only, e.g. "mobile", "Firefox", "Android" |
| `utm_source` | Unless `ANALYTICS_UTM=false` |

Never stored: IP address, User-Agent, full referrer, anything that identifies a visitor.

**Visitors** are told apart by a keyed hash of page, shortened IP (last IPv4 byte
dropped, IPv6 cut to /48) and User-Agent. The key and the hashes live only in memory and
are replaced by the first open of the next day. After a restart, people who come back that day
count again.

**Not counted:** bots and link previews, prefetches, `HEAD` and other requests that aren't page
loads, the unlock form of a locked page, and your own opens (signed in, or with an API key).

**Objection:** a browser that sends `Sec-GPC: 1` or `DNT: 1` adds to the opens, nothing else.

## Why these limits

- EDPB Guidelines 2/2023 (v2), paragraphs 43, 49-51 and 55: reading headers, source tags in
  links and IP addresses can fall under ePrivacy Article 5(3) even without cookies.
  Paragraph 56: that does not always mean consent is needed.
- CNIL's self-assessment for consent-free audience measurement (July 2025): no UTM or
  campaign ids, referrer host only, major versions at most, IP shortened, visitor hash
  tied to one site and limited in time, statistics only, a way to object, and its page
  asks for at most 25 months of retention.
- CNIL's rules are French. No Slovak rule or exemption was checked. This is not legal advice.

## Acceptance checks

- Open a page in a browser: its opens go from 0 to 1 and it has 1 visitor.
- Open it again from the same browser: 2 opens, still 1 visitor.
- Follow a link from another site: that site's host is listed, without path or query.
- Open `/page?utm_source=newsletter`: listed by default; not with `ANALYTICS_UTM=false`.
- Fetch it as Slackbot or curl, or open it while signed in: nothing changes.
- Open a locked page: counted after the password, not when the form shows.
- Delete the page and publish a new one under the same name: it starts at 0.
- `htmlet stats <slug>` and `get_page_stats` give the same numbers as the web UI.
- A `READ_KEYS` key can't read the stats.
- Search the data directory for the visitor's IP or User-Agent: not there.

## Code map

- **Entry:** `app/main.py`. `serve()` is the public catch-all and the only place a page is
  sent. `lifespan` creates the folder tables. `_file_entry()` builds each entry for both the
  API and MCP `list_pages`. `delete_file()` is used by the API and by MCP `delete_page`.
- **Storage pattern to copy:** `app/folders.py` (SQLite in `DATA_DIR`, `_connect()`, one
  function per query). Uvicorn runs one process, so memory is shared by all requests.
- **Access:** `require_auth` on `files_api`; `tool_allowed` closes untagged tools to
  `READ_KEYS`; `session_cookie_valid` and `header_key_ok` recognise the owner;
  `client_key()` in `app/unlock.py` shows how IPs are normalised.
- **UI:** `app/static/index.js` (`rowEl`, `toggleEditor`) and `app/templates/index.html`.
  No component library: plain DOM code and the CSS classes `mini`, `prow`, `pedit`.
- **CLI:** `client/htmlet.py`, standard library only, Python 3.8+. `traces.printable()`
  strips terminal escapes.
- **Must not change:** existing JSON fields, page response headers and bodies, status codes.
- **Tests to extend:** the tool lists in `tests/test_mcp.py`; `stored_files()` in
  `tests/conftest.py` must ignore the new database, as it does the folder one.
- **Keep in sync:** both compose files, `.env.example`, `README.md`, `AGENTS.md`,
  `skills/htmlet/SKILL.md`.

## Decisions

- Decided by the user: `utm_source` is on by default, although CNIL's checklist for analytics without consent excludes campaign tags. `ANALYTICS_UTM=false` turns it off. Only `utm_source`, not the other tags.
- Ruling: one counter per value, no raw event log (because it can't be traced to a person and stays small).
- Ruling: at most 100 different referrers or sources per page and day, and 5,000 new ones a day on all pages, the rest as "other" (because anyone can send made-up ones and fill the disk).
- Ruling: exact numbers, not rounded to ten as CNIL recommends (because most pages have few opens and rounding would hide them).
- Ruling: days older than 25 months are deleted.
- Ruling: no country or language (country needs a location database; the sources don't cover language), no time on page (needs a script in the page), no folder counts.
- Ruling: a broken, locked or slow counts database never stops the server, a page or the page list (because pages matter more than counts). A page waits at most about half a second, then the open is lost and logged.
- Assumption: repeat opens within 60 seconds may come from the browser cache and aren't counted.
- Ruling: full suite yes, in parallel groups (because CI runs only the tests and the change touches page serving).

## Prototype scope

Level L1. Keep the real app, its routes and UI, and import them in place. The sandbox adds
the analytics module, an entry point that hooks it into `serve()`, the stats route and the
UI panel. Nothing is stubbed except the data directory and the key. CLI, MCP, docs and config
files wait for the integration.

## Integration outline

1. `app/analytics.py` with its tests, and the two settings.
2. `app/main.py` and `app/models.py`: count in `serve()`, stats route, list fields, MCP
   tool, clean-up on delete.
3. Web UI panel.
4. CLI command.
5. Compose files, `.env.example`, README with a privacy note, AGENTS.md, skill.
