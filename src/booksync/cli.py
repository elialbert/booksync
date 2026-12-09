"""Local user/token/tenant administration and server-wide sync maintenance."""

import argparse
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booksync.api.schemas.credentials import TokenCreate
from booksync.auth.management import create_named_token
from booksync.auth.passwords import hash_password
from booksync.auth.users import create_user, find_user
from booksync.config import Settings
from booksync.db import create_db_engine
from booksync.library.bulk_import import bulk_import
from booksync.library.extract import reextract_books
from booksync.storage import upload_path
from booksync.sync.prune import prune, reset_epoch
from booksync.tenants import (
    add_member,
    create_tenant,
    find_tenant,
    remove_member,
    set_disabled,
)


def _password(stdin: bool) -> str:
    if stdin:
        # Read a single line so a trailing newline isn't part of the password.
        password = sys.stdin.readline(4098).removesuffix("\n").removesuffix("\r")
    else:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords do not match.")
    if not password or len(password) > 4096:
        raise ValueError("Password must contain 1 to 4096 characters.")
    return password


def _tenant_command(engine, settings: Settings, args: argparse.Namespace) -> str:
    """`tenant add`, `team add` and `team remove` (§3.1)."""
    with Session(engine) as session:
        if args.command == "tenant":
            tenant = create_tenant(session, args.name)
            session.commit()
            return f"Tenant {tenant.name} created ({tenant.id})."
        tenant = find_tenant(session, args.tenant)
        if tenant is None:
            raise ValueError("Tenant not found.")
        user = find_user(session, args.user)
        if user is None:
            raise ValueError("User not found.")
        move = add_member if args.action == "add" else remove_member
        discarded = move(session, tenant, user.id)
        session.commit()
    # Partial upload files go only after the rows are gone for good.
    for upload_id in discarded:
        upload_path(settings.data_dir, upload_id).unlink(missing_ok=True)
    return f"Team {args.action} completed."


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="booksync")
    commands = parser.add_subparsers(dest="command", required=True)
    user = commands.add_parser("user")
    actions = user.add_subparsers(dest="action", required=True)
    for name in ("add", "passwd", "disable", "enable"):
        action = actions.add_parser(name)
        action.add_argument("name")
        if name in {"add", "passwd"}:
            action.add_argument("--password-stdin", action="store_true")
        if name == "add":
            action.add_argument("--tenant", help="Existing tenant name or UUID")
    tenant = commands.add_parser("tenant")
    tenant_actions = tenant.add_subparsers(dest="action", required=True)
    tenant_actions.add_parser("add").add_argument("name")
    team = commands.add_parser("team")
    team_actions = team.add_subparsers(dest="action", required=True)
    for name in ("add", "remove"):
        action = team_actions.add_parser(name)
        action.add_argument("tenant")
        action.add_argument("user")
    token = commands.add_parser("token")
    token_actions = token.add_subparsers(dest="action", required=True)
    token_add = token_actions.add_parser("add")
    token_add.add_argument("user")
    token_add.add_argument("name")
    token_add.add_argument("--kind", choices=("api", "agent"), default="api")
    token_add.add_argument("--scope", choices=("read", "write"), action="append")
    token_add.add_argument("--expires-days", type=int)
    books = commands.add_parser("books")
    books_actions = books.add_subparsers(dest="action", required=True)
    books_actions.add_parser(
        "reextract", help="Re-run EPUB metadata and cover extraction"
    )
    books_import = books_actions.add_parser(
        "import", help="Bulk import a folder of EPUB/Kindle books"
    )
    books_import.add_argument("directory", type=Path, help="Folder of books to import")
    books_import.add_argument("--user", required=True, help="Target username or email")
    books_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report dedupe groups without modifying the library",
    )
    books_import.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Write a detailed import report (.json or text/Markdown)",
    )
    sync = commands.add_parser("sync")
    sync_actions = sync.add_subparsers(dest="action", required=True)
    sync_actions.add_parser("prune")
    sync_actions.add_parser("reset-epoch")
    commands.add_parser("converter-serve", help="Run the isolated Calibre worker")
    args = parser.parse_args(argv)
    settings = Settings()
    if args.command == "converter-serve":
        from booksync.converter import serve

        serve(settings)
        return 0
    engine = create_db_engine(settings)
    if args.command == "books":
        if args.action == "import":
            try:
                result = bulk_import(
                    engine,
                    settings,
                    directory=args.directory,
                    username=args.user,
                    dry_run=args.dry_run,
                    report_path=args.report,
                )
            except (ValueError, OSError) as error:
                print(f"Error: {error}", file=sys.stderr)
                return 1
            finally:
                engine.dispose()
            return 1 if result.failed else 0
        try:
            summary = reextract_books(engine, settings.data_dir)
        finally:
            engine.dispose()
        print(
            f"Checked {summary.checked} books: {summary.changed} updated, "
            f"{summary.failed} failed."
        )
        return 1 if summary.failed else 0
    secret = None
    try:
        if args.command in {"tenant", "team"}:
            print(_tenant_command(engine, settings, args))
            return 0
        if args.command == "sync":
            with Session(engine) as session:
                if args.action == "prune":
                    print(prune(session, settings))
                else:
                    reset_epoch(session)
                    print("Sync epoch reset completed.")
            return 0
        with Session(engine) as session:
            existing = find_user(
                session, args.user if args.command == "token" else args.name
            )
            if args.command == "token":
                if existing is None:
                    raise ValueError("User not found.")
                if args.expires_days is not None and args.expires_days <= 0:
                    raise ValueError("Expiry days must be positive.")
                if args.kind == "agent" and args.scope is not None:
                    if set(args.scope) != {"read", "write"}:
                        raise ValueError("Agent tokens require read and write scopes.")
                try:
                    expires_at = (
                        datetime.now(UTC) + timedelta(days=args.expires_days)
                        if args.expires_days is not None
                        else None
                    )
                    data = TokenCreate(
                        name=args.name,
                        kind=args.kind,
                        scopes=args.scope
                        if args.scope is not None
                        else (["read", "write"] if args.kind == "agent" else ["read"]),
                        expires_at=expires_at,
                    )
                except (ValidationError, OverflowError) as error:
                    raise ValueError("Invalid token name or expiry.") from error
                secret, _ = create_named_token(session, existing.id, data)
            elif args.action == "add":
                if existing is not None:
                    raise ValueError("Username already exists.")
                target = None
                if args.tenant is not None:
                    target = find_tenant(session, args.tenant)
                    if target is None:
                        raise ValueError("Tenant not found.")
                create_user(session, args.name, _password(args.password_stdin), target)
            else:
                if existing is None:
                    raise ValueError("User not found.")
                if args.action == "passwd":
                    existing.password_hash = hash_password(
                        _password(args.password_stdin)
                    )
                else:
                    set_disabled(session, existing.id, args.action == "disable")
            session.commit()
    except IntegrityError:
        # A concurrent add can race the lookup; never print SQL or bound secrets.
        noun = "tenant name" if args.command == "tenant" else "username"
        print(f"Error: {noun} already exists.", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(secret if secret is not None else f"User {args.action} completed.")
    return 0
