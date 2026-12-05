"""Local-only user administration. Passwords never appear in command arguments."""

import argparse
import getpass
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booksync.auth.passwords import hash_password
from booksync.auth.users import create_user, find_user
from booksync.config import Settings
from booksync.db import create_db_engine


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
    args = parser.parse_args(argv)
    engine = create_db_engine(Settings())
    try:
        with Session(engine) as session:
            existing = find_user(session, args.name)
            if args.action == "add":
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
    print(f"User {args.action} completed.")
    return 0
