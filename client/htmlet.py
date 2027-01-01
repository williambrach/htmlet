#!/usr/bin/env python3
"""htmlet CLI — upload / list / get / delete HTML pages, and share agent traces.

Standard library only (no dependencies), so it runs anywhere Python 3.8+ exists.

Config via flags or environment:
    HTMLET_SERVER   base URL, e.g. https://share.example.com
    HTMLET_KEY      upload API key

Examples:
    htmlet upload page.html                 # auto slug -> html-N
    htmlet upload page.html --slug landing  # explicit slug (overwrites)
    htmlet list
    htmlet get landing -o out.html
    htmlet delete landing
    htmlet trace push --dry-run             # show what would be uploaded
    htmlet trace push --pr 12               # this branch's agent sessions -> PR 12
    htmlet trace list --pr 12
    htmlet trace show 1a2b3c4d5e6f7a8b
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from client import traces
except ImportError:  # run as a script: python client/htmlet.py
    import traces  # ty: ignore[unresolved-import]


def _server(args: argparse.Namespace) -> str:
    server = (args.server or os.environ.get("HTMLET_SERVER", "")).rstrip("/")
    if not server:
        sys.exit("error: no server set (pass --server or set HTMLET_SERVER)")
    return server


def _key(args: argparse.Namespace) -> str:
    key = args.key or os.environ.get("HTMLET_KEY", "")
    if not key:
        sys.exit("error: no API key set (pass --key or set HTMLET_KEY)")
    return key


def _request(
    method: str,
    url: str,
    *,
    data: bytes | None = None,
    key: str | None = None,
    content_type: str = "text/html; charset=utf-8",
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    if key:
        req.add_header("X-API-Key", key)
    if data is not None:
        req.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        sys.exit(f"error: could not reach server: {exc.reason}")


def _print_json_or_fail(status: int, body: bytes) -> dict:
    try:
        parsed = json.loads(body or b"{}")
    except json.JSONDecodeError:
        sys.exit(
            f"error: unexpected response ({status}): {body[:200].decode('utf-8', 'replace')}"
        )
    if status >= 400:
        sys.exit(f"error ({status}): {parsed.get('detail', parsed)}")
    return parsed


def cmd_upload(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    try:
        data = (
            sys.stdin.buffer.read()
            if args.file == "-"
            else Path(args.file).read_bytes()
        )
    except OSError as exc:
        sys.exit(f"error: cannot read {args.file}: {exc}")
    if args.slug:
        status, body = _request(
            "PUT", f"{server}/api/files/{args.slug}", data=data, key=key
        )
    else:
        status, body = _request("POST", f"{server}/api/upload", data=data, key=key)
    result = _print_json_or_fail(status, body)
    print(result["url"])


def cmd_list(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    query = []
    if args.limit is not None:
        query.append(f"limit={args.limit}")
    if args.offset:
        query.append(f"offset={args.offset}")
    query_string = "?" + "&".join(query) if query else ""
    url = f"{server}/api/files{query_string}"
    status, body = _request("GET", url, key=key)
    result = _print_json_or_fail(status, body)
    files = result.get("files", [])
    if not files:
        print("(no files)")
        return
    for item in files:
        print(f"{item['slug']:<24} {item['size']:>9}  {item['url']}")
    total = result.get("total")
    if isinstance(total, int) and total > len(files):
        print(f"... showing {len(files)} of {total} (use --limit/--offset)")


def cmd_get(args: argparse.Namespace) -> None:
    server = _server(args)
    status, body = _request("GET", f"{server}/{args.slug}")
    if status >= 400:
        sys.exit(f"error ({status}): {body[:200].decode('utf-8', 'replace')}")
    if args.output:
        with open(args.output, "wb") as handle:
            handle.write(body)
        print(f"wrote {len(body)} bytes -> {args.output}")
    else:
        sys.stdout.buffer.write(body)


def cmd_delete(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    status, body = _request("DELETE", f"{server}/api/files/{args.slug}", key=key)
    result = _print_json_or_fail(status, body)
    print(f"deleted {result['deleted']}")


def _pick_sessions(
    args: argparse.Namespace, checkout: traces.Checkout, branch: str
) -> list[traces.Session]:
    """The sessions named with --session, else the ones that worked on the branch."""
    if args.session:
        return [_named_session(name, checkout, branch) for name in args.session]
    if branch in (checkout.default_branch or "main", "main", "master"):
        # Most sessions touch the default branch, including unrelated ones.
        raise traces.TraceError(
            f"'{branch}' is the default branch; switch to your feature branch, or "
            "pick sessions with --session"
        )
    recent = traces.find_sessions(checkout.roots, branch, args.days)
    found = [session for session in recent if session.branch == branch]
    if found:
        return found
    lines = [f"no agent session worked on '{branch}' in the last {args.days:g} days"]
    if recent:
        lines.append("recent sessions in this repository (pass one with --session):")
    for session in recent[:5]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(session.modified))
        lines.append(f"  {session.id}  {session.agent}  {when}  {session.branch}")
    raise traces.TraceError("\n".join(lines))


def _named_session(name: str, checkout: traces.Checkout, branch: str) -> traces.Session:
    if Path(name).is_file():
        return traces.open_session(Path(name))
    every = traces.find_sessions(checkout.roots, branch, days=36500)
    found = [session for session in every if session.id.startswith(name)]
    if len(found) != 1:
        problem = "several sessions match" if found else "no session matches"
        raise traces.TraceError(f"{problem} '{name}' in this repository")
    return found[0]


def cmd_trace_push(args: argparse.Namespace) -> None:
    server, key = ("", "") if args.dry_run else (_server(args), _key(args))
    checkout = traces.read_checkout()
    branch = args.branch or checkout.branch
    if not branch:
        raise traces.TraceError("no branch is checked out; pass --branch")
    pull = traces.find_pull_request(args.pr, args.repo) if args.pr else None
    if pull and pull.branch != branch:
        raise traces.TraceError(
            f"pull request {pull.number} is for branch '{pull.branch}', not '{branch}'"
        )
    repo = pull.repo if pull else args.repo or traces.repo_from_remote(checkout.remote)
    sessions = _pick_sessions(args, checkout, branch)
    known = traces.known_secrets(checkout.roots)
    if args.key:
        known.add(args.key)

    # Oldest first: the server lists traces by when they were uploaded.
    for session in reversed(sessions):
        cleaner = traces.Cleaner(known)
        cleaned = traces.read_trace(session, cleaner)
        if not cleaned["steps"]:
            print(f"skipped {session.id}: nothing in it yet", file=sys.stderr)
            continue
        trace = {
            "repo": repo,
            "branch": branch,
            "commit": traces.commit_of(branch),
            "pr": args.pr,
            "agent": session.agent,
            "session_id": session.id,
            **cleaned,
        }
        print(
            f"{session.agent} {session.id}: {len(cleaned['steps'])} steps, "
            f"{cleaner.masked} secrets masked",
            file=sys.stderr,
        )
        if args.dry_run:
            print(json.dumps(trace, indent=2, ensure_ascii=False))
            continue
        data = json.dumps(trace).encode()
        status, body = _request(
            "POST",
            f"{server}/api/traces",
            data=data,
            key=key,
            content_type="application/json",
        )
        print(_print_json_or_fail(status, body)["url"])

    if pull and not args.dry_run and not args.no_comment:
        found: list[dict] = []
        total = 1
        while len(found) < total:
            page = _find_traces(
                server, key, repo=repo, pr=pull.number, offset=len(found)
            )
            total = page["total"] if page["traces"] else 0
            found += page["traces"]
        if found:
            comment = traces.comment_on(pull, found)
            print(f"listed on the pull request: {comment}", file=sys.stderr)


def _find_traces(server: str, key: str, **query: str | int | None) -> dict:
    given = {name: value for name, value in query.items() if value is not None}
    url = f"{server}/api/traces?{urllib.parse.urlencode(given)}"
    return _print_json_or_fail(*_request("GET", url, key=key))


def cmd_trace_list(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    repo = args.repo or traces.repo_from_remote(traces.read_checkout().remote)
    result = _find_traces(server, key, repo=repo, pr=args.pr, branch=args.branch)
    if not result["traces"]:
        print("(no traces)")
        return
    for item in result["traces"]:
        pr = f"#{item['pr']}" if item["pr"] else "-"
        print(
            f"{item['id']}  {pr:<6} {item['agent']:<12} {item['step_count']:>5} steps  "
            f"{traces.printable(item['branch'])}  {traces.printable(item['title'])}"
        )
    if result["total"] > result["count"]:
        print(f"... showing {result['count']} of {result['total']}")


def _trace_url(server: str, trace_id: str) -> str:
    return f"{server}/api/traces/{urllib.parse.quote(trace_id, safe='')}"


def cmd_trace_show(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    offset = 0
    while offset is not None:
        query = f"?offset={offset}"
        if args.conversation:
            query += "&conversation_only=true"
        url = _trace_url(server, args.id) + query
        page = _print_json_or_fail(*_request("GET", url, key=key))
        for step in page["steps"]:
            label = step["role"].replace("_", " ")
            tool = f" {step['tool']}" if step["tool"] else ""
            failed = " (failed)" if step["error"] else ""
            heading = f"--- {step['index']} {label}{tool}{failed}"
            print(traces.printable(f"{heading}\n{step['text']}\n"))
        offset = page["next_offset"]


def cmd_trace_delete(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    status, body = _request("DELETE", _trace_url(server, args.id), key=key)
    print(f"deleted {_print_json_or_fail(status, body)['deleted']}")


def cmd_genkey(args: argparse.Namespace) -> None:
    print(secrets.token_hex(args.bytes))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="htmlet", description="htmlet CLI")
    parser.add_argument("--server", help="base URL (or HTMLET_SERVER)")
    parser.add_argument("--key", help="API key (or HTMLET_KEY)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("upload", help="upload an HTML file ('-' for stdin)")
    p_up.add_argument("file")
    p_up.add_argument(
        "--slug", help="explicit slug (overwrites); omit to auto-generate"
    )
    p_up.set_defaults(func=cmd_upload)

    p_ls = sub.add_parser("list", help="list uploaded pages")
    p_ls.add_argument(
        "--limit", type=int, default=None, help="max rows (server caps at 1000)"
    )
    p_ls.add_argument("--offset", type=int, default=0, help="skip the first N rows")
    p_ls.set_defaults(func=cmd_list)

    p_get = sub.add_parser("get", help="fetch a page's HTML")
    p_get.add_argument("slug")
    p_get.add_argument("-o", "--output", help="write to file instead of stdout")
    p_get.set_defaults(func=cmd_get)

    p_del = sub.add_parser("delete", help="delete a page")
    p_del.add_argument("slug")
    p_del.set_defaults(func=cmd_delete)

    _add_trace_commands(sub.add_parser("trace", help="share agent sessions for review"))

    p_gen = sub.add_parser(
        "genkey", help="generate a random API key to put in API_KEYS"
    )
    p_gen.add_argument(
        "--bytes", type=int, default=32, help="entropy in bytes (default 32)"
    )
    p_gen.set_defaults(func=cmd_genkey)
    return parser


def _add_trace_commands(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="trace_command", required=True)
    repo_help = "owner/name (default: from the 'origin' remote)"

    p_push = sub.add_parser(
        "push", help="upload the Claude Code and Codex sessions of this branch"
    )
    p_push.add_argument(
        "--dry-run", action="store_true", help="print what would be uploaded, and stop"
    )
    p_push.add_argument(
        "--pr", type=int, help="link to this pull request and list the traces on it"
    )
    p_push.add_argument(
        "--no-comment", action="store_true", help="with --pr: don't comment on it"
    )
    p_push.add_argument("--branch", help="default: the branch that is checked out")
    p_push.add_argument("--repo", help=repo_help)
    p_push.add_argument(
        "--session",
        action="append",
        metavar="ID_OR_FILE",
        help="push this session instead of the branch's (repeatable)",
    )
    p_push.add_argument(
        "--days", type=float, default=30, help="how far back to look (default 30)"
    )
    p_push.set_defaults(func=cmd_trace_push)

    p_ls = sub.add_parser("list", help="list a repository's traces, newest first")
    p_ls.add_argument("--pr", type=int, help="only traces of this pull request")
    p_ls.add_argument("--branch", help="only this branch; with --pr, either matches")
    p_ls.add_argument("--repo", help=repo_help)
    p_ls.set_defaults(func=cmd_trace_list)

    p_show = sub.add_parser("show", help="print a trace")
    p_show.add_argument("id")
    p_show.add_argument(
        "--conversation", action="store_true", help="leave out tool calls and results"
    )
    p_show.set_defaults(func=cmd_trace_show)

    p_del = sub.add_parser("delete", help="delete a trace")
    p_del.add_argument("id")
    p_del.set_defaults(func=cmd_trace_delete)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        args.func(args)
    except traces.TraceError as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
