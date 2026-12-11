"""``shpindex-agent``: a thin CLI over the device-library routes (spec §21.9).

Runs anywhere with Python and httpx; it never imports server modules and needs
no database or server settings. Configuration comes from ``SHPINDEX_URL`` and a
token (``SHPINDEX_TOKEN`` or the file in ``SHPINDEX_TOKEN_FILE``).

Exit codes: 0 everything applied, 1 some items not applied (conflict, gone,
rejected), 2 usage, configuration or network/server error.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import stat
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

DEFAULT_TOKEN_FILE = "~/.config/shpindex/agent-token"
BATCH = 100
PAGE = 500
MAX_RETRY_WAIT = 30  # seconds we are willing to sleep for one 429
MAX_ATTEMPTS = 4
MAX_RESTARTS = 5
MAX_REDIRECTS = 3
PENDING = "pending until app foreground"

_sleep = time.sleep  # patched in tests
_secrets: set[str] = set()
_SECRET_RE = re.compile(r"(?i)bearer\s+\S+|bks_[A-Za-z0-9_\-]+")


def redact(text: str) -> str:
    """Scrub the token and anything bearer-shaped from text we print."""
    for secret in _secrets:
        text = text.replace(secret, "[redacted]")
    return _SECRET_RE.sub("[redacted]", text)


def redact_data(value: Any) -> Any:
    """Redact every string in a JSON-able structure (before serializing)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_data(v) for v in value]
    if isinstance(value, dict):
        return {redact(str(k)): redact_data(v) for k, v in value.items()}
    return value


class CliError(Exception):
    """A user-facing failure; exit code 2."""

    # True when an earlier attempt of the request may have been processed.
    uncertain = False


# --------------------------------------------------------------------- config


class Config:
    def __init__(self, url: str, token: str, verbose: bool = False):
        self.url = url.rstrip("/")
        self.token = token
        _secrets.add(token)
        self.verbose = verbose


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_config(verbose: bool = False, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    url = env.get("SHPINDEX_URL", "").strip()
    if not url:
        raise CliError(
            "SHPINDEX_URL is not set (for example https://books.example.com)."
        )
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise CliError("SHPINDEX_URL must be an http(s) URL.")
    if parts.scheme == "http" and not _is_loopback(parts.hostname):
        raise CliError(
            "Refusing plain http to a non-loopback host; use https "
            "(the token would travel unencrypted)."
        )
    token = env.get("SHPINDEX_TOKEN", "").strip()
    if not token:
        path = Path(env.get("SHPINDEX_TOKEN_FILE") or DEFAULT_TOKEN_FILE).expanduser()
        try:
            mode = path.stat().st_mode
            token = path.read_text().strip()
        except OSError:
            raise CliError(
                f"No token: set SHPINDEX_TOKEN or put it in {path} "
                "(see docs/agent-cli.md)."
            ) from None
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            print(
                f"warning: {path} is readable by other users; run chmod 600 on it.",
                file=sys.stderr,
            )
    if not token:
        raise CliError("The token is empty.")
    return Config(url, token, verbose)


# ----------------------------------------------------------------------- http

_MESSAGES = {
    401: "The token was rejected (invalid, revoked or expired).",
    403: "This token is not allowed to do that (use an owner-created agent token).",
}


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    default = 443 if parts.scheme == "https" else 80
    return parts.scheme, (parts.hostname or "").lower(), parts.port or default


class Api:
    def __init__(self, config: Config, client: httpx.Client | None = None):
        self.config = config
        self.client = client or httpx.Client(timeout=30.0)

    def _log(self, text: str) -> None:
        if self.config.verbose:
            print(redact(text), file=sys.stderr)

    def request(
        self, method: str, path: str, *, params: dict | None = None, body: Any = None
    ) -> Any:
        url = self.config.url + path
        origin = _origin(url)
        headers = {"Authorization": f"Bearer {self.config.token}"}
        redirects = 0
        attempts = 0
        uncertain = False
        while True:
            try:
                response = self.client.request(
                    method,
                    url,
                    params=params,
                    json=body,
                    headers=headers,
                    follow_redirects=False,
                )
            except httpx.HTTPError as error:
                # The request may or may not have been processed; callers send
                # idempotent op_ids, so resend the identical payload.
                attempts += 1
                uncertain = True
                if attempts >= MAX_ATTEMPTS:
                    failure = CliError(
                        f"Network error talking to the server ({type(error).__name__})."
                    )
                    failure.uncertain = True
                    raise failure from None
                self._log(f"network error ({type(error).__name__}); retrying")
                _sleep(2**attempts)
                continue
            self._log(f"{method} {path} -> {response.status_code}")
            if response.is_redirect:
                redirects += 1
                location = response.headers.get("location", "")
                target = urljoin(url, location)
                if _origin(target) != origin or redirects > MAX_REDIRECTS:
                    raise CliError(
                        "The server redirected to another origin; "
                        "refusing to send the token there."
                    )
                url, params = target, None
                continue
            retry_after = None
            if response.status_code == 429:
                try:
                    retry_after = int(response.headers.get("retry-after", ""))
                except ValueError:
                    retry_after = 5
                if retry_after > MAX_RETRY_WAIT:
                    raise CliError(
                        f"Rate limited; the server asks to wait {retry_after}s. "
                        "Try again later."
                    )
            elif response.status_code in (500, 502, 503, 504):
                retry_after = 2 ** (attempts + 1)
                uncertain = True
            if retry_after is not None:
                attempts += 1
                if attempts >= MAX_ATTEMPTS:
                    failure = _http_error(response)
                    failure.uncertain = uncertain
                    raise failure
                self._log(f"waiting {retry_after}s before retrying")
                _sleep(retry_after)
                continue
            if response.status_code >= 400:
                failure = _http_error(response)
                failure.uncertain = uncertain
                raise failure
            if response.status_code == 204 or not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                raise CliError("The server sent a response that is not JSON.") from None

    def get(self, path: str, **params: Any) -> Any:
        return self.request(
            "GET", path, params={k: v for k, v in params.items() if v is not None}
        )


class HttpProblem(CliError):
    def __init__(self, status: int, code: str, reason: str, message: str):
        super().__init__(message)
        self.status, self.code, self.reason = status, code, reason


def _http_error(response: httpx.Response) -> HttpProblem:
    code = reason = detail = ""
    try:
        data = response.json()
        code = str(data.get("code") or "")
        reason = str(data.get("reason") or "")
        detail = str(data.get("detail") or "")
    except (ValueError, AttributeError):
        pass
    status = response.status_code
    if code == "device_library_unsupported":
        message = (
            "That device has not enabled library management yet; "
            "open the app on it once, then retry."
        )
    elif status == 404:
        message = "Not found (check the device)."
    elif status == 410 and code == "gone":
        message = "That device has been revoked."
    elif status == 429:
        message = "Rate limited; try again later."
    elif status in _MESSAGES:
        message = _MESSAGES[status]
    else:
        message = f"Server error {status}" + (f" ({code})" if code else "")
        if detail and status < 500:
            message += f": {detail}"
    return HttpProblem(status, code, reason, message)


# ------------------------------------------------------------------- helpers


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def paged(api: Api, path: str, key: str, **params: Any) -> dict:
    """Read every page; restart the whole read when the library changed."""
    for _ in range(MAX_RESTARTS):
        items: list = []
        token = None
        first: dict | None = None
        try:
            while True:
                page = api.get(path, limit=PAGE, page_token=token, **params)
                first = first or page
                items.extend(page[key])
                token = page.get("next_page_token")
                if not token:
                    break
        except HttpProblem as error:
            if error.code in ("precondition_failed", "cursor_expired"):
                continue
            raise
        return {**(first or {}), key: items}
    raise CliError("The library kept changing while reading it; try again.")


def pick_device(api: Api, wanted: str | None) -> dict:
    devices = [d for d in api.get("/v1/devices") if not d.get("revoked_at")]
    if wanted:
        low = wanted.lower()
        exact = [
            d for d in devices if d["id"].lower() == low or d["name"].lower() == low
        ]
        found = exact or [
            d
            for d in devices
            if d["id"].lower().startswith(low) or d["name"].lower().startswith(low)
        ]
        if len(found) == 1:
            return found[0]
        if not found:
            raise CliError(
                f"No device matches {wanted!r}. Run `shpindex-agent devices`."
            )
        raise CliError(
            f"{wanted!r} matches several devices:\n"
            + "\n".join(f"  {d['name']} ({d['id']})" for d in found)
        )
    ios = [
        d
        for d in devices
        if d.get("platform") == "ios"
        and (d.get("library_management") or {}).get("supported")
    ]
    if len(ios) == 1:
        return ios[0]
    if not ios:
        raise CliError(
            "No supported iOS device found. Open the app on the phone once "
            "(`shpindex-agent devices` shows what the server knows)."
        )
    raise CliError(
        "More than one supported iOS device; pass --device:\n"
        + "\n".join(f"  {d['name']} ({d['id']})" for d in ios)
    )


def book_catalog(api: Api) -> dict[str, dict]:
    books: dict[str, dict] = {}
    for removed in ("false", "true"):
        for book in paged(api, "/v1/books", "items", removed=removed)["items"]:
            books[book["id"]] = book
    return books


def title_of(books: dict[str, dict], book_id: str) -> str:
    return (books.get(book_id) or {}).get("title") or book_id


def resolve_books(api: Api, names: list[str]) -> list[str]:
    """Book IDs for UUIDs or exact titles; stops with candidates otherwise."""
    ids: list[str] = []
    problems: list[str] = []
    for name in names:
        if _is_uuid(name):
            ids.append(str(uuid.UUID(name)))
            continue
        found = paged(api, "/v1/books", "items", q=name)["items"]
        exact = [b for b in found if b["title"].casefold() == name.casefold()]
        if len(exact) == 1:
            ids.append(exact[0]["id"])
            continue
        shown = exact or found
        if not shown:
            problems.append(f"No book matches {name!r}.")
            continue
        head = "is ambiguous" if exact else "matches no title exactly"
        lines = [f"{name!r} {head}; candidates:"]
        lines += [
            f"  {b['id']}  {b['title']}"
            + (f" — {', '.join(author_names(b))}" if author_names(b) else "")
            for b in shown[:10]
        ]
        problems.append("\n".join(lines))
    if problems:
        raise CliError("\n".join(problems) + "\nNothing was sent.")
    return list(dict.fromkeys(ids))


def emit(args: argparse.Namespace, data: Any, text: str) -> None:
    if args.json:
        print(json.dumps(redact_data(data), indent=2))
    else:
        print(redact(text))


def author_names(book: dict) -> list[str]:
    names = []
    for author in book.get("authors") or []:
        name = author.get("name") if isinstance(author, dict) else author
        if name:
            names.append(str(name))
    return names


def short(book_id: str) -> str:
    return book_id[:8]


def desired_state(item: dict) -> str | None:
    return (item.get("desired") or {}).get("state")


def status_of(item: dict) -> tuple[str, str]:
    """(label, detail) for a library item: pending until a matching report."""
    desired = item.get("desired") or {}
    state, rev = desired.get("state"), desired.get("rev", 0)
    report = item.get("on_device")
    if state is None:
        return "no intent", ""
    if not report or report.get("desired_rev") != rev:
        held = ""
        if report:
            held = f" (last seen {'present' if report['present'] else 'absent'})"
        return PENDING, held
    outcome, reason = report["outcome"], report.get("reason")
    if outcome in ("failed", "skipped"):
        return outcome, reason or ""
    want = state == "pinned"
    if report["present"] != want:
        return PENDING, " (report does not satisfy this revision)"
    return "done", outcome


# ------------------------------------------------------------------ commands


def cmd_devices(api: Api, args: argparse.Namespace) -> int:
    devices = [d for d in api.get("/v1/devices") if not d.get("revoked_at")]
    rows = []
    for d in devices:
        lm = d.get("library_management") or {}
        rows.append(
            f"{d['name']:<24} {d['platform']:<8} "
            f"{'supported' if lm.get('supported') else 'unsupported':<12} "
            f"last report: {lm.get('last_reported_at') or 'never'}  [{d['id']}]"
        )
    emit(args, devices, "\n".join(rows) or "No devices.")
    return 0


def read_library(api: Api, device: dict) -> dict:
    return paged(api, f"/v1/devices/{device['id']}/library", "items")


def cmd_library(api: Api, args: argparse.Namespace) -> int:
    device = pick_device(api, args.device)
    library = read_library(api, device)
    books = book_catalog(api)
    items = []
    for item in library["items"]:
        present = (item.get("on_device") or {}).get("present")
        if desired_state(item) is None and not present:
            continue
        items.append({**item, "title": title_of(books, item["book_id"])})
    groups = {
        "Pinned": [i for i in items if desired_state(i) == "pinned"],
        "Evicted": [i for i in items if desired_state(i) == "evicted"],
        "On device (no intent)": [
            i
            for i in items
            if desired_state(i) is None and (i.get("on_device") or {}).get("present")
        ],
    }
    out = [f"{device['name']} ({device['id']})"]
    for name, rows in groups.items():
        if not rows:
            continue
        out.append(f"\n{name}:")
        for i in rows:
            label, detail = status_of(i)
            held = i.get("on_device")
            where = (
                "unknown"
                if not held
                else ("on device" if held["present"] else "absent")
            )
            extra = (
                f"  [{label}{(': ' + detail) if detail and label != PENDING else ''}]"
                if label != "no intent"
                else ""
            )
            out.append(f"  {short(i['book_id'])}  {i['title']}  — {where}{extra}")
    if len(out) == 1:
        out.append("\nNothing pinned, evicted or on the device.")
    emit(
        args,
        {"device": device, "epoch": library["epoch"], "items": items},
        "\n".join(out),
    )
    return 0


def cmd_intent(api: Api, args: argparse.Namespace, state: str | None) -> int:
    device = pick_device(api, args.device)
    ids = resolve_books(api, args.books)  # nothing is sent if any name fails
    library = read_library(api, device)
    revs = {
        i["book_id"]: (i.get("desired") or {}).get("rev", 0) for i in library["items"]
    }
    items = []
    for book_id in ids:
        item: dict[str, Any] = {
            "op_id": str(uuid.uuid4()),
            "book_id": book_id,
            "desired_state": state,
        }
        if book_id in revs:
            item["base_rev"] = revs[book_id]
        items.append(item)
    books = book_catalog(api)
    results: list[dict] = []
    fatal: CliError | None = None
    for start in range(0, len(items), BATCH):
        batch = items[start : start + BATCH]
        try:
            response = api.request(
                "POST",
                f"/v1/devices/{device['id']}/library/desired",
                body={
                    "epoch": library["epoch"],
                    "tenant_id": library["tenant_id"],
                    "items": batch,
                },
            )
        except CliError as error:
            fatal = error
            # A whole-request 4xx applied nothing; anything else (timeout, 5xx)
            # may have committed, so its outcome is unknown.
            applied_nothing = (
                isinstance(error, HttpProblem)
                and error.status < 500
                and not error.uncertain
            )
            for item in batch:
                results.append(
                    {
                        "book_id": item["book_id"],
                        "op_id": item["op_id"],
                        "status": "not_applied" if applied_nothing else "unknown",
                    }
                )
            for item in items[start + BATCH :]:
                results.append(
                    {
                        "book_id": item["book_id"],
                        "op_id": item["op_id"],
                        "status": "not_attempted",
                    }
                )
            break
        results.extend(response["results"])
    verb = {"pinned": "pin", "evicted": "evict", None: "clear"}[state]
    lines = []
    for r in results:
        detail = ""
        if r["status"] == "conflict":
            detail = "changed on the server since read; run again to retry"
        elif r["status"] == "rejected":
            detail = (r.get("error") or {}).get("detail", "")
        elif r["status"] == "gone":
            detail = "book not found in your library"
        elif r["status"] == "not_applied":
            detail = "the server refused the whole request; nothing applied"
        elif r["status"] == "unknown":
            detail = (
                f"outcome unknown (op_id {r['op_id']}); check `status` "
                "before running again"
            )
        elif r["status"] == "not_attempted":
            detail = "not attempted (an earlier batch failed)"
        elif r["status"] == "applied":
            detail = "intent cleared" if state is None else f"{verb}: {PENDING}"
        lines.append(
            f"{r['status']:<9} {title_of(books, r['book_id'])} ({short(r['book_id'])})"
            + (f" — {detail}" if detail else "")
        )
    emit(args, {"device_id": device["id"], "results": results}, "\n".join(lines))
    if fatal:
        raise fatal
    return 0 if all(r["status"] == "applied" for r in results) else 1


def cmd_status(api: Api, args: argparse.Namespace) -> int:
    device = pick_device(api, args.device)
    wanted = set(resolve_books(api, args.books)) if args.books else None
    library = read_library(api, device)
    books = book_catalog(api)
    rows, data = [], []
    for item in library["items"]:
        if desired_state(item) is None or (wanted and item["book_id"] not in wanted):
            continue
        label, detail = status_of(item)
        data.append(
            {
                "book_id": item["book_id"],
                "title": title_of(books, item["book_id"]),
                "desired": item["desired"],
                "on_device": item.get("on_device"),
                "status": label,
                "detail": detail,
            }
        )
        rows.append(
            f"{desired_state(item):<8} {title_of(books, item['book_id'])} "
            f"({short(item['book_id'])}) — {label}"
            + (f": {detail}" if detail and label != PENDING else detail)
        )
    emit(
        args,
        {"device_id": device["id"], "items": data},
        "\n".join(rows) or "No intents.",
    )
    return 0


def cmd_activity(api: Api, args: argparse.Namespace) -> int:
    device = pick_device(api, args.device)
    wanted = set(resolve_books(api, args.books)) if args.books else None
    path = f"/v1/devices/{device['id']}/library/activity"
    events: list[dict] = []
    for _ in range(MAX_RESTARTS):
        events, token = [], None
        try:
            while len(events) < args.limit:
                page = api.get(path, limit=min(PAGE, args.limit), page_token=token)
                events.extend(page["events"])
                token = page.get("next_page_token")
                if not token:
                    break
        except HttpProblem as error:
            if error.code in ("precondition_failed", "cursor_expired"):
                continue
            raise
        break
    else:
        raise CliError("The activity log kept changing; try again.")
    books = book_catalog(api)
    events = [e for e in events if not wanted or e.get("book_id") in wanted][
        : args.limit
    ]
    lines = []
    for e in events:
        if e["event"] == "intent_set":
            what = (
                f"{e['actor']} set {e.get('desired_state') or 'cleared'} "
                f"(rev {e['desired_rev']})"
            )
        elif e["event"] == "intent_cleared":
            what = f"{e['actor']} cleared the intent (rev {e['desired_rev']})"
        elif e["event"] != "device_report":
            what = f"{e['event']} (rev {e.get('desired_rev')})"
        else:
            what = (
                f"device reported {e.get('outcome')}"
                + (f" ({e['reason']})" if e.get("reason") else "")
                + f", present={e.get('present')} (rev {e['desired_rev']})"
            )
        lines.append(
            f"{e['created_at']}  {title_of(books, e.get('book_id') or '')}: {what}"
        )
    emit(
        args,
        {"device_id": device["id"], "events": events},
        "\n".join(lines) or "No activity.",
    )
    return 0


# ---------------------------------------------------------------------- main


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # never echo argv values (could be a secret)
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: invalid arguments (see --help)", file=sys.stderr)
        sys.exit(2)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="shpindex-agent",
        description="Manage which books are on a phone (spec §21.9). "
        "Exit codes: 0 all applied, 1 some items not applied, "
        "2 usage/config/network error.",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="log requests (never the token)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_: str, books: str | None = None) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        p.add_argument("--json", action="store_true", help="machine-readable output")
        if name != "devices":
            p.add_argument("--device", help="device name, unique prefix or ID")
        if books:
            p.add_argument(
                "books",
                nargs="+" if books == "+" else "*",
                metavar="BOOK",
                help="book ID or exact title",
            )
        return p

    add("devices", "list devices")
    add("library", "pinned, evicted and on-device books")
    add("pin", "keep books on the device (downloads at next app foreground)", "+")
    add("evict", "remove books from the device only (not from the library)", "+")
    add("clear", "clear the pin/evict intent (does not touch the file)", "+")
    add("status", "pending / done / failed per book with an intent", "*")
    p = add("activity", "recent intents and device reports", "*")
    p.add_argument("--limit", type=int, default=20)
    return parser


def main(argv: list[str] | None = None, *, client: httpx.Client | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        api = Api(load_config(args.verbose), client)
        if args.command == "devices":
            return cmd_devices(api, args)
        if args.command == "library":
            return cmd_library(api, args)
        if args.command == "pin":
            return cmd_intent(api, args, "pinned")
        if args.command == "evict":
            return cmd_intent(api, args, "evicted")
        if args.command == "clear":
            return cmd_intent(api, args, None)
        if args.command == "status":
            return cmd_status(api, args)
        return cmd_activity(api, args)
    except CliError as error:
        print(f"error: {redact(str(error))}", file=sys.stderr)
        return 2


def entry() -> None:
    sys.exit(main())


if __name__ == "__main__":
    entry()
