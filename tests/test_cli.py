import io
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.passwords import verify_password
from booksync.auth.tokens import hash_token
from booksync.auth.users import create_user
from booksync.cli import main
from booksync.models import Device, SyncState, Token, User


@pytest.fixture
def cli_database(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", db_engine.url.render_as_string(hide_password=False)
    )


def test_agent_read_only_scope_has_actionable_error(db_engine, cli_database, capsys):
    with Session(db_engine) as session:
        create_user(session, "eli", "password")
        session.commit()
    assert (
        main(["token", "add", "eli", "agent", "--kind", "agent", "--scope", "read"])
        == 1
    )
    assert "Agent tokens require read and write scopes." in capsys.readouterr().err
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 0


def test_user_add_stdin(
    db_engine: Engine,
    cli_database: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("stdin password\n"))
    assert main(["user", "add", "Eli", "--password-stdin"]) == 0
    with Session(db_engine) as session:
        user = session.scalar(select(User))
        assert user.username == "Eli"
        assert user.disabled_at is None
        assert verify_password("stdin password", user.password_hash)
        state = session.get(SyncState, 1)
        assert (state.head_rev, state.min_valid_rev) == (0, 0)
        assert state.epoch
    output = capsys.readouterr()
    assert "stdin password" not in output.out + output.err
    assert main(["user", "add", "ELI", "--password-stdin"]) == 1
    assert "already exists" in capsys.readouterr().err


def test_user_prompt_passwd_disable_enable(
    client: TestClient,
    db_engine: Engine,
    cli_database: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = iter(
        ["initial password", "initial password", "new password", "new password"]
    )
    monkeypatch.setattr("booksync.cli.getpass.getpass", lambda _: next(answers))
    assert main(["user", "add", "eli"]) == 0
    assert main(["user", "passwd", "ELI"]) == 0
    with Session(db_engine) as session:
        user = session.scalar(select(User))
        assert verify_password("new password", user.password_hash)
        assert not verify_password("initial password", user.password_hash)
    data = {
        "username": "eli",
        "password": "new password",
        "device": {"name": "Phone", "platform": "ios"},
    }
    token = client.post("/v1/auth/login", json=data).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert main(["user", "disable", "ELI"]) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(User)).disabled_at <= datetime.now(UTC)
    assert client.get("/v1/me", headers=headers).json()["code"] == "user_disabled"
    assert (
        client.post("/v1/auth/login", json=data).json()["code"] == "invalid_credentials"
    )
    assert main(["user", "enable", "eli"]) == 0
    assert client.get("/v1/me", headers=headers).status_code == 200
    assert client.post("/v1/auth/login", json=data).status_code == 200


@pytest.mark.parametrize("action", ["passwd", "disable", "enable"])
def test_missing_user(cli_database: None, action: str) -> None:
    assert main(["user", action, "missing"]) == 1


@pytest.mark.parametrize("password", ["", "\n", "x" * 4097])
def test_invalid_stdin_password(
    db_engine: Engine,
    cli_database: None,
    monkeypatch: pytest.MonkeyPatch,
    password: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(password))
    assert main(["user", "add", "eli", "--password-stdin"]) == 1
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0
        assert session.scalar(select(func.count()).select_from(SyncState)) == 1


def test_password_confirmation_mismatch(
    db_engine: Engine, cli_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter(["secret one", "secret two"])
    monkeypatch.setattr("booksync.cli.getpass.getpass", lambda _: next(answers))
    assert main(["user", "add", "eli"]) == 1
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(User)) == 0


def test_passwd_stdin(
    db_engine: Engine, cli_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("first\n"))
    assert main(["user", "add", "eli", "--password-stdin"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("second\n"))
    assert main(["user", "passwd", "eli", "--password-stdin"]) == 0
    with Session(db_engine) as session:
        user = session.scalar(select(User))
        assert verify_password("second", user.password_hash)
        assert not verify_password("first", user.password_hash)


@pytest.mark.parametrize(
    "options", [[], ["--scope", "read", "--scope", "write", "--expires-days", "7"]]
)
def test_token_add(
    client: TestClient,
    db_engine: Engine,
    cli_database: None,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
) -> None:
    with Session(db_engine) as session:
        user = create_user(session, "Eli", "password")
        session.commit()
        user_id = user.id
    before = datetime.now(UTC)
    assert main(["token", "add", "ELI", "notes agent", *options]) == 0
    output = capsys.readouterr()
    secret = output.out.strip()
    assert re.fullmatch(r"bks_[A-Z2-7]{52}", secret)
    assert not output.err
    with Session(db_engine) as session:
        token = session.scalar(select(Token))
        assert token.user_id == user_id
        assert token.token_hash == hash_token(secret)
        assert token.prefix == secret[:8]
        assert token.name == "notes agent"
        assert token.kind == "api"
        assert token.scopes == (["read", "write"] if options else ["read"])
        if options:
            assert before + timedelta(days=7) <= token.expires_at
            assert token.expires_at <= datetime.now(UTC) + timedelta(days=7)
        else:
            assert token.expires_at is None
        device = session.get(Device, token.device_id)
        assert device.user_id == user_id
        assert device.name == "notes agent"
        assert device.platform == "agent"
    response = client.get("/v1/me", headers={"Authorization": f"Bearer {secret}"})
    assert response.status_code == 200
    assert response.json()["device"]["name"] == "notes agent"


@pytest.mark.parametrize(
    "name,options",
    [
        ("", []),
        ("x" * 256, []),
        ("agent", ["--expires-days", "0"]),
        ("agent", ["--expires-days", "-1"]),
        ("agent", ["--expires-days", "999999999999999999999"]),
    ],
)
def test_token_add_invalid_input(
    db_engine: Engine,
    cli_database: None,
    capsys: pytest.CaptureFixture[str],
    name: str,
    options: list[str],
) -> None:
    with Session(db_engine) as session:
        create_user(session, "eli", "password")
        session.commit()
    assert main(["token", "add", "eli", name, *options]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "Error:" in output.err
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 0
        assert session.scalar(select(func.count()).select_from(Device)) == 0


def test_token_add_missing_user(
    db_engine: Engine, cli_database: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["token", "add", "missing", "agent"]) == 1
    output = capsys.readouterr()
    assert not output.out
    assert "User not found" in output.err
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 0
        assert session.scalar(select(func.count()).select_from(Device)) == 0


def test_cli_can_mint_agent_token(cli_database, db_engine, library_users, capsys):
    assert (
        main(
            [
                "token",
                "add",
                "reader-0",
                "Librarian",
                "--kind",
                "agent",
                "--expires-days",
                "30",
            ]
        )
        == 0
    )
    secret = capsys.readouterr().out.strip()
    assert secret.startswith("bks_")
    with Session(db_engine) as session:
        token = session.scalar(
            select(Token).where(Token.token_hash == hash_token(secret))
        )
        assert token.kind == "agent"
        assert token.expires_at > datetime.now(UTC)
        assert token.scopes == ["read", "write"]
    assert (
        main(
            [
                "token",
                "add",
                "reader-0",
                "Limited",
                "--kind",
                "agent",
                "--scope",
                "read",
            ]
        )
        == 1
    )


def test_agent_token_with_read_only_scope_explains_why(
    db_engine: Engine, cli_database: None, capsys: pytest.CaptureFixture[str]
) -> None:
    with Session(db_engine) as session:
        create_user(session, "eli", "password")
        session.commit()
    args = ["token", "add", "eli", "bot", "--kind", "agent", "--scope", "read"]
    assert main(args) == 1
    assert "read and write scopes" in capsys.readouterr().err
