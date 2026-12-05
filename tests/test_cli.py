import io
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.passwords import verify_password
from booksync.cli import main
from booksync.models import SyncState, User


@pytest.fixture
def cli_database(db_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", db_engine.url.render_as_string(hide_password=False)
    )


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
