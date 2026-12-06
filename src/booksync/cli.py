"""Local user/token administration and server-wide sync maintenance."""

import argparse
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booksync.api.schemas.credentials import TokenCreate
from booksync.auth.management import create_api_token
from booksync.auth.passwords import hash_password
from booksync.auth.users import create_user, find_user
from booksync.config import Settings
from booksync.db import create_db_engine
from booksync.library.extract import reextract_books
from booksync.sync.prune import prune, reset_epoch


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
    token = commands.add_parser("token")
    token_actions = token.add_subparsers(dest="action", required=True)
    token_add = token_actions.add_parser("add")
    token_add.add_argument("user")
    token_add.add_argument("name")
    token_add.add_argument("--scope", choices=("read", "write"), action="append")
    token_add.add_argument("--expires-days", type=int)
    books = commands.add_parser("books")
    books_actions = books.add_subparsers(dest="action", required=True)
    books_actions.add_parser(
        "reextract", help="Re-run EPUB metadata and cover extraction"
    )
    sync = commands.add_parser("sync")
    sync_actions = sync.add_subparsers(dest="action", required=True)
    sync_actions.add_parser("prune")
    sync_actions.add_parser("reset-epoch")
    args = parser.parse_args(argv)
    settings = Settings()
    engine = create_db_engine(settings)
    if args.command == "books":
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
                try:
                    expires_at = (
                        datetime.now(UTC) + timedelta(days=args.expires_days)
                        if args.expires_days is not None
                        else None
                    )
                    data = TokenCreate(
                        name=args.name,
                        scopes=args.scope if args.scope is not None else ["read"],
                        expires_at=expires_at,
                    )
                except (ValidationError, OverflowError) as error:
                    raise ValueError("Invalid token name or expiry.") from error
                secret, _ = create_api_token(session, existing.id, data)
            elif args.action == "add":
                if existing is not None:
                    raise ValueError("Username already exists.")
                create_user(session, args.name, _password(args.password_stdin))
            else:
                if existing is None:
                    raise ValueError("User not found.")
                if args.action == "passwd":
                    existing.password_hash = hash_password(
                        _password(args.password_stdin)
                    )
                else:
                    existing.disabled_at = (
                        datetime.now(UTC) if args.action == "disable" else None
                    )
            session.commit()
    except IntegrityError:
        # A concurrent add can race the lookup; never print SQL or bound secrets.
        print("Error: username already exists.", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(secret if secret is not None else f"User {args.action} completed.")
    return 0
