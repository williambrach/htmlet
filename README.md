# htmlet

Host HTML pages at clean public URLs. Upload `page.html`, get back
`https://your-domain/html-1` — it renders in the browser as real HTML.
Group pages into folders and share one folder link so visitors can choose a page.

Uploading needs an API key. Viewing is public, unless a page has a password.

![htmlet web UI — drag an HTML file in and get a live URL back](docs/screenshot.png)

## Deploy

```bash
cp .env.example .env     # set API_KEYS (generate one: openssl rand -hex 32)
docker compose up -d     # pulls the prebuilt image from GHCR
# open http://localhost:8080
```

That's it — one compose file, all config comes from `.env` at start. Uploaded
pages persist in the `htmlet-data` Docker volume (created automatically).

- **Want pages as plain files on the host?** Swap the volume for `- ./data:/data` in the compose file, then `mkdir -p data && sudo chown 10001:10001 data` (sudo not needed on Docker Desktop / macOS).
- **Hacking on the code?** `docker compose up -d --build` builds from source instead.
- **Production TLS?** [docs/traefik/](docs/traefik/docker-compose.yml) adds Let's Encrypt HTTPS, rate limits, and admin/pages origin isolation.

## Use

**Web UI** — open the site, sign in with your key, drop an `.html` file, get the
live URL. The **•••** menu beside a page lets you replace or delete it and set a
password. The number beside it shows [how often it was opened](#see-who-opens-a-page).
Create a folder, select it beside each page, then copy its public `/f/<folder>`
link. Visitors can search and open pages from that link. Deleting a folder leaves
its pages and individual URLs intact.

**curl**

```bash
KEY=your-api-key
SRV=http://localhost:8080

# Upload (auto URL like /html-1)
curl -X POST --data-binary @page.html -H "X-API-Key: $KEY" $SRV/api/upload

# Upload to a chosen name
curl -X PUT --data-binary @page.html -H "X-API-Key: $KEY" $SRV/api/files/landing

# List / delete
curl -H "X-API-Key: $KEY" $SRV/api/files
curl -X DELETE -H "X-API-Key: $KEY" $SRV/api/files/landing

# Create a folder, add pages, share its URL
curl -X POST -H "X-API-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"slug":"project"}' $SRV/api/folders
curl -X PUT -H "X-API-Key: $KEY" $SRV/api/folders/project/pages/landing
curl -H "X-API-Key: $KEY" $SRV/api/folders
# Share $SRV/f/project (public, no key needed)
```

Each page belongs to at most one folder. Adding it to another folder moves it.
`DELETE /api/folders/<folder>/pages/<page>` removes membership;
`DELETE /api/folders/<folder>` removes only the folder. Existing flat page URLs
and upload commands keep working. A folder link is public and lists the names of all
its pages; one with a password still asks for it when opened. Folder metadata persists
in `folders.sqlite3` inside the configured data directory.

The CLI offers the same workflow: `htmlet folder create project`,
`htmlet folder add project landing`, and `htmlet folder list`. Use
`htmlet folder remove project landing` or `htmlet folder delete project` to
ungroup pages. The MCP tools are `create_folder`, `add_to_folder`, `list_folders`,
`remove_from_folder` and `delete_folder`; `list_pages` can list one folder.

**Agents (Claude Code / Codex)** — [skills/htmlet/](skills/htmlet/SKILL.md) is an
[Agent Skill](https://agentskills.io) that teaches an agent to publish its HTML
output (reports, dashboards, demos) to your htmlet server and hand back the live
URL. Every running instance serves its own copy at `/skill.md`, so installing
needs no clone — one curl against your server:

```bash
# Claude Code (use .claude/skills/ in a repo for a project-scoped install)
mkdir -p ~/.claude/skills/htmlet && curl -fsSL https://your-domain/skill.md -o ~/.claude/skills/htmlet/SKILL.md

# Codex
mkdir -p ~/.agents/skills/htmlet && curl -fsSL https://your-domain/skill.md -o ~/.agents/skills/htmlet/SKILL.md
```

(No server yet? Swap the URL for
`https://raw.githubusercontent.com/williambrach/htmlet/main/skills/htmlet/SKILL.md`.)

Then set `HTMLET_SERVER` and `HTMLET_KEY` in the agent's environment and ask for
things like *"publish this report with htmlet"* — the agent uploads the file and
returns the shareable link. Named slugs are idempotent, so the agent can keep
updating a page without changing its URL.

**MCP** — every instance is also an [MCP](https://modelcontextprotocol.io) server
at `/mcp` (Streamable HTTP), with tools to publish, list, read and delete pages, to
group them into folders, to split a receipt, and to read [agent traces](#agent-traces).
It takes the same API keys, sent as a bearer token:

```bash
# Claude Code
claude mcp add --transport http htmlet https://your-domain/mcp --header "Authorization: Bearer $HTMLET_KEY"

# Codex
codex mcp add htmlet --url https://your-domain/mcp --bearer-token-env-var HTMLET_KEY
```

In Claude (web, desktop, mobile), add a
[custom connector](https://claude.com/docs/connectors/custom/add-unlisted) with the URL
`https://your-domain/mcp` and sign-in method **API key**. Enter your key and send it as
**Authorization: Bearer**; `/mcp` doesn't accept `x-api-key`. If the dialog has no
**API key** option, choose **No sign-in** and add a request header `authorization` with
the value `Bearer your-api-key`.
Claude connects from Anthropic's servers, so your instance has to be reachable over
public HTTPS. ChatGPT can't send an API key, so it doesn't work with `/mcp`.

On a public domain, set `BASE_URL`: `/mcp` refuses hosts it doesn't know. With the
Traefik setup, connect to `https://ADMIN_HOST/mcp`.

MCP suits small pages. Requests are capped at 4 MiB *after* JSON encoding, where every
quote and line break counts double, and reading a page back stops at 150,000 bytes.
Use the API or CLI for anything larger.

**Split a receipt** — the `publish_split` tool turns a receipt into a page where you tap
who had what and everyone sees how much they pay. Send your assistant a photo of the
receipt and some names; the server checks that the lines add up to the total. The split
is saved in the link, so sharing the link shares the split. Give it an IBAN too, and the
page shows where to send the money.

For coding agents there is a short guide,
[skills/htmlet-split/](skills/htmlet-split/SKILL.md):

```bash
# Claude Code (for Codex use ~/.agents/skills/htmlet-split)
mkdir -p ~/.claude/skills/htmlet-split && curl -fsSL https://raw.githubusercontent.com/williambrach/htmlet/main/skills/htmlet-split/SKILL.md -o ~/.claude/skills/htmlet-split/SKILL.md
```

## Password-protect a page

A page with a password shows an unlock form first. Passwords are 8 to 256
characters. Replacing the page keeps its password.

**Web UI** — fill in the password field when you publish, or open the **•••** menu
beside a page to set, change or remove it.

**curl and CLI** (`client/htmlet.py` reads `HTMLET_SERVER` and `HTMLET_KEY`)

```bash
read -rs PAGE_PASSWORD   # type the password, then Enter

# Publish with a password
curl -X PUT -F file=@page.html --form-string "password=$PAGE_PASSWORD" \
  -H "X-API-Key: $KEY" $SRV/api/files/landing

# Remove it: the page becomes public
curl -X DELETE -H "X-API-Key: $KEY" $SRV/api/files/landing/password

# CLI: asks for the password, or reads it with --password-file PATH
python3 client/htmlet.py upload page.html --slug landing --ask-password
python3 client/htmlet.py password landing --ask-password   # set or change
python3 client/htmlet.py password landing --remove
```

**MCP** — `publish_page` takes an optional `password`. It stays in the
conversation history, so don't reuse a personal one. No tool removes a password.

Limits:

- Use HTTPS, or the password travels in plain text.
- Pages are not encrypted on disk.
- A locked page won't unlock inside another site's iframe.
- Deleting a page and creating it again drops its password.
- Adding a password to a public page can take a minute to reach everyone, because
  browsers and proxies may cache public pages for that long.
- Each client IP gets 10 wrong passwords a minute. Behind a proxy, set
  `FORWARDED_ALLOW_IPS` correctly, or all visitors share that limit.

## See who opens a page

Every page counts its opens. Nothing is added to the page, and visitors get no cookie.

- **Web UI** — click the number of opens beside a page.
- **CLI** — `htmlet stats landing --days 90`
- **API** — `GET /api/files/landing/stats?days=90`
- **MCP** — `get_page_stats`

You see opens and visitors per day, and opens by referrer, device, browser and system. Add
`?utm_source=newsletter` to a link you share, and its opens are listed under that source.
Days are in UTC and kept for 25 months. Deleting a page deletes its counts.

**Not counted:** bots and link previews, the password form of a locked page, and your own
opens while you are signed in on that host. Your own are counted when you come from a link
in another site or app, because the browser then doesn't send your sign-in. Browsers and
proxies may cache a public page for a minute (`SERVE_CACHE_CONTROL`), and opens from a
cache aren't counted either.

**Privacy** — htmlet stores only counters. It never stores an IP address, a User-Agent or
the full address of the referring page, only its host. To tell visitors apart within a day, it
keeps a hash of the page, a shortened IP address and the User-Agent in memory, with a
random key. The first open of the next day replaces both, and a restart loses them, so
visitor numbers are approximate. A browser that sends `Sec-GPC` or `DNT` only adds to the opens.

This follows most of what the French regulator CNIL
[asks of analytics without consent](https://www.cnil.fr/fr/cookies-solutions-pour-les-outils-de-mesure-daudience),
but not all of it: `utm_source` is counted, numbers are exact instead of rounded, and the way
to object is a browser setting instead of a link on the page. Your country's rules may
differ, and you still have to tell visitors about it in your privacy notice. The server's
access log is separate and does contain IP addresses.

- `ANALYTICS_UTM=false` leaves out `utm_source`. CNIL's checklist for analytics without
  consent excludes campaign tags, so you may need consent to count them.
- `ANALYTICS=false` switches counting off.

## Agent traces

Link the coding-agent sessions behind a pull request to it, so a review agent can read
why the code looks the way it does. Traces are private: unlike pages, reading one needs
a key.

```bash
uv tool install git+https://github.com/williambrach/htmlet   # the htmlet CLI
export HTMLET_SERVER=https://your-domain HTMLET_KEY=your-api-key

# On your feature branch, after pushing it
htmlet trace push --dry-run   # print exactly what would be uploaded
htmlet trace push --pr 12     # upload it and list it in a comment on PR 12
```

This finds the Claude Code and Codex sessions that worked on the branch. Pushing again
replaces their traces and updates the comment. `--pr` uses the
[GitHub CLI](https://cli.github.com); without it, traces are only linked to the branch.
Codex records only the branch a session started on, so name a session that switched
branches with `--session`.

**What gets uploaded** — the whole session: prompts, replies, tool calls and shortened
tool results, but not the model's private reasoning or subagents' own sessions. Keys,
passwords and tokens in known formats are masked on your machine first, and so are the
secrets in your environment and `.env` files. That can't catch everything: check the dry
run before you push a session that handled sensitive data.

**Review agents** read traces with the MCP tools `list_traces` and `get_trace` (or
`htmlet trace list --pr 12` and `htmlet trace show <id>`). Give them a key from
`READ_KEYS`: it can read traces and nothing else, so a review agent that gets tricked
can't change your pages.

## Config

Everything is an environment variable — see [.env.example](.env.example).
Only `API_KEYS` is required (comma-separated: add a key per user, remove one to revoke).
`READ_KEYS` adds keys that can only read agent traces.
A few rarely needed ones (such as `SLUG_PREFIX`) are only in
[app/config.py](app/config.py); to set those, add them to `environment:` in the
compose file.
