#!/usr/bin/env python3
"""htmlet CLI — upload / list / get / delete HTML pages, and set their passwords.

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

Page passwords (no option takes the password itself, so it stays out of shell
history and `ps`):
    htmlet upload page.html --ask-password                # prompts twice
    htmlet upload page.html --password-file secret.txt    # '-' reads stdin
    htmlet password landing --ask-password                # lock or change
    htmlet password landing --remove                      # public again
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import sys
import unicodedata
import urllib.error
import urllib.request
import warnings
from pathlib import Path
from urllib.parse import quote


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


def _prompt_password() -> str:
    try:
        with warnings.catch_warnings():
            # Without a terminal getpass would echo what is typed: refuse instead.
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Page password: ")
            again = getpass.getpass("Again: ")
    except (getpass.GetPassWarning, EOFError):
        sys.exit("error: cannot prompt for a password here (use --password-file)")
    if password != again:
        sys.exit("error: the passwords do not match")
    return password


def _password_from_file(path: str) -> str:
    try:
        raw = sys.stdin.buffer.read() if path == "-" else Path(path).read_bytes()
        # -sig: editors on Windows may start the file with a byte order mark.
        password = raw.decode("utf-8-sig")
    except OSError as exc:
        # Not the path: it may be the password itself, passed by mistake.
        sys.exit(f"error: cannot read the password file: {exc.strerror}")
    except UnicodeDecodeError:
        sys.exit("error: the password file is not UTF-8")
    for newline in ("\r\n", "\n"):
        if password.endswith(newline):
            return password[: -len(newline)]
    return password


def _password(args: argparse.Namespace) -> str | None:
    """The password the options ask for, checked; None if they ask for none."""
    if args.ask_password:
        password = _prompt_password()
    elif args.password_file is not None:
        password = _password_from_file(args.password_file)
    else:
        return None
    # The server's rules, so that a refused password never leaves this machine.
    normalised = unicodedata.normalize("NFC", password)
    if (
        not 8 <= len(normalised) <= 256
        or not normalised.strip()
        or any(unicodedata.category(c) in ("Cc", "Cs") for c in normalised)
    ):
        sys.exit("error: password must be 8 to 256 characters")
    return password


def _multipart(data: bytes, password: str) -> tuple[bytes, str]:
    """The page and its password as a form body, with its Content-Type."""
    boundary = secrets.token_hex(16)
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="password"\r\n\r\n'
        f"{password}\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="page.html"\r\n'
        "Content-Type: text/html; charset=utf-8\r\n\r\n"
    )
    body = head.encode("utf-8") + data + f"\r\n--{boundary}--\r\n".encode("ascii")
    return body, f"multipart/form-data; boundary={boundary}"


def _require_protected(result: dict, url: str) -> None:
    """A server from before page passwords ignores the field and publishes anyway."""
    if result.get("protected") is not True:
        sys.exit(
            f"error: the server ignored the password: the page at {url} is PUBLIC "
            "(upgrade the server, or delete the page)"
        )


def cmd_upload(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    if args.file == "-" and args.password_file == "-":
        sys.exit("error: the page and the password cannot both come from stdin")
    password = _password(args)
    try:
        data = (
            sys.stdin.buffer.read()
            if args.file == "-"
            else Path(args.file).read_bytes()
        )
    except OSError as exc:
        sys.exit(f"error: cannot read {args.file}: {exc}")
    content_type = "text/html; charset=utf-8"
    if password is not None:
        data, content_type = _multipart(data, password)
    if args.slug:
        method, url = "PUT", f"{server}/api/files/{quote(args.slug, safe='')}"
    else:
        method, url = "POST", f"{server}/api/upload"
    status, body = _request(method, url, data=data, key=key, content_type=content_type)
    result = _print_json_or_fail(status, body)
    if password is not None:
        _require_protected(result, result["url"])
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
        mark = "  (password)" if item.get("protected") else ""
        print(f"{item['slug']:<24} {item['size']:>9}  {item['url']}{mark}")
    total = result.get("total")
    if isinstance(total, int) and total > len(files):
        print(f"... showing {len(files)} of {total} (use --limit/--offset)")


def cmd_get(args: argparse.Namespace) -> None:
    server = _server(args)
    # Only a locked page needs the key, so it stays optional here.
    key = args.key or os.environ.get("HTMLET_KEY", "")
    status, body = _request("GET", f"{server}/{args.slug}", key=key)
    if status == 401:
        sys.exit(
            "error (401): this page has a password; fetching it needs a valid "
            "API key (pass --key or set HTMLET_KEY)"
        )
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


def cmd_password(args: argparse.Namespace) -> None:
    server, key = _server(args), _key(args)
    password = _password(args)
    # Quoted: a "?" in the slug would turn this into an upload of the password.
    url = f"{server}/api/files/{quote(args.slug, safe='')}/password"
    if password is None:
        status, body = _request("DELETE", url, key=key)
    else:
        status, body = _request(
            "PUT",
            url,
            data=json.dumps({"password": password}).encode("utf-8"),
            key=key,
            content_type="application/json",
        )
    result = _print_json_or_fail(status, body)
    page_url = result.get("url") or f"{server}/{args.slug}"
    if password is None:
        print(f"password removed: {page_url} is public")
    else:
        _require_protected(result, page_url)
        print(f"password set: {page_url}")


def _add_password_options(group: argparse._MutuallyExclusiveGroup) -> None:
    group.add_argument(
        "--ask-password", action="store_true", help="prompt for a page password"
    )
    group.add_argument(
        "--password-file", metavar="PATH", help="read the page password ('-' stdin)"
    )


def cmd_genkey(args: argparse.Namespace) -> None:
    print(secrets.token_hex(args.bytes))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="htmlet", description="htmlet CLI")
    parser.add_argument("--server", help="base URL (or HTMLET_SERVER)")
    parser.add_argument("--key", help="API key (or HTMLET_KEY)")
    sub = parser.add_subparsers(dest="command", required=True)

    # No abbreviations: "--password secret" must not pass for --password-file.
    p_up = sub.add_parser(
        "upload", help="upload an HTML file ('-' for stdin)", allow_abbrev=False
    )
    p_up.add_argument("file")
    p_up.add_argument(
        "--slug", help="explicit slug (overwrites); omit to auto-generate"
    )
    _add_password_options(p_up.add_mutually_exclusive_group())
    p_up.set_defaults(func=cmd_upload)

    p_pw = sub.add_parser(
        "password", help="set or remove a page's password", allow_abbrev=False
    )
    p_pw.add_argument("slug")
    how = p_pw.add_mutually_exclusive_group(required=True)
    _add_password_options(how)
    how.add_argument("--remove", action="store_true", help="make the page public")
    p_pw.set_defaults(func=cmd_password)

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

    p_gen = sub.add_parser(
        "genkey", help="generate a random API key to put in API_KEYS"
    )
    p_gen.add_argument(
        "--bytes", type=int, default=32, help="entropy in bytes (default 32)"
    )
    p_gen.set_defaults(func=cmd_genkey)
    return parser


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
