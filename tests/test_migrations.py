import logging
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.mark.parametrize("override", [False, True])
def test_offline_migrations_use_configured_url(
    monkeypatch: pytest.MonkeyPatch, override: bool
) -> None:
    output = StringIO()
    config = Config(str(ALEMBIC_INI), output_buffer=output)
    url = "postgresql+psycopg://booksync:booksync@localhost/booksync"
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "invalid" if override else url)
    if override:
        config.set_main_option("sqlalchemy.url", url)
    logger = logging.getLogger("booksync.migration_test")
    monkeypatch.setattr(logger, "disabled", False)

    command.upgrade(config, "head", sql=True)

    assert "0001_baseline" in output.getvalue()
    assert not logger.disabled


def test_upgrade_head_uses_supplied_database(
    database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", "invalid")
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

    command.upgrade(config, "head")

    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_revision() == (
                ScriptDirectory.from_config(config).get_current_head()
            )
    finally:
        engine.dispose()


def test_auth_migration_matches_models(db_engine) -> None:
    from alembic.autogenerate import compare_metadata

    from booksync.db import Base

    with db_engine.connect() as connection:
        assert (
            compare_metadata(MigrationContext.configure(connection), Base.metadata)
            == []
        )


def test_auth_migration_downgrade_upgrade_seeds_singleton(db_engine: Engine) -> None:
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    epochs = []
    for _ in range(2):
        command.downgrade(config, "0001_baseline")
        with db_engine.connect() as connection:
            assert MigrationContext.configure(connection).get_current_revision() == (
                "0001_baseline"
            )
            assert not {"users", "devices", "tokens", "sync_state"}.intersection(
                inspect(connection).get_table_names()
            )
        command.upgrade(config, "head")
        with db_engine.connect() as connection:
            state = (
                connection.execute(text("SELECT * FROM sync_state")).mappings().one()
            )
            assert state["id"] == 1
            assert (state["head_rev"], state["min_valid_rev"]) == (0, 0)
            assert state["epoch"] and state["epoch"] not in epochs
            epochs.append(state["epoch"])
            assert MigrationContext.configure(connection).get_current_revision() == (
                ScriptDirectory.from_config(config).get_current_head()
            )


@pytest.mark.parametrize("state_id", [0, 1, 2])
def test_sync_state_rejects_other_rows(db_engine: Engine, state_id: int) -> None:
    with db_engine.begin() as connection:
        with pytest.raises(IntegrityError) as error, connection.begin_nested():
            connection.execute(
                text("INSERT INTO sync_state (id, epoch) VALUES (:id, 'extra')"),
                {"id": state_id},
            )
        expected = "pk_sync_state" if state_id == 1 else "ck_sync_state_singleton"
        assert error.value.orig.diag.constraint_name == expected


@pytest.mark.parametrize(
    "table,column,value,constraint",
    [
        ("devices", "platform", "bad", "ck_devices_platform"),
        ("tokens", "kind", "bad", "ck_tokens_kind"),
        ("tokens", "scopes", ["admin"], "ck_tokens_scopes"),
        ("tokens", "token_hash", b"short", "ck_tokens_hash_length"),
        ("tokens", "prefix", "short", "ck_tokens_prefix_length"),
    ],
)
def test_auth_migration_check_constraints(
    db_engine: Engine, table: str, column: str, value: object, constraint: str
) -> None:
    from uuid import uuid4

    from sqlalchemy.orm import Session

    from booksync.models import Device, Tenant, Token, User

    with Session(db_engine) as session:
        tenant = Tenant(name="constraint-probe", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        user = User(
            username="constraint-probe", password_hash="unused", tenant_id=tenant.id
        )
        session.add(user)
        session.flush()
        device = Device(user_id=user.id, name="Probe", platform="ios")
        session.add(device)
        session.flush()
        token = Token(
            user_id=user.id,
            device_id=device.id,
            kind="device",
            scopes=["read"],
            token_hash=uuid4().bytes + uuid4().bytes,
            prefix="bks_test",
        )
        session.add(token)
        session.flush()
        setattr(device if table == "devices" else token, column, value)
        with pytest.raises(IntegrityError) as error:
            session.flush()
        assert error.value.orig.diag.constraint_name == constraint


def test_positions_migration_revision_name():
    scripts = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    revision = scripts.get_revision("0004_positions")
    assert revision.revision == "0004_positions"
    assert revision.down_revision == "0003_library"


def test_agent_library_rollback_preserves_credentials(db_engine, library_users):
    from sqlalchemy.orm import Session

    from booksync.auth.tokens import mint_token

    user = library_users[0]
    with Session(db_engine) as session:
        _, token = mint_token(
            session, user_id=user.user_id, device_id=user.device_id, kind="agent"
        )
        session.flush()
        token_id, digest = token.id, token.token_hash
        session.commit()
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0011_ink_annotations")
    try:
        with db_engine.connect() as connection:
            assert "device_library_intents" not in inspect(connection).get_table_names()
            row = connection.execute(
                text("SELECT kind, token_hash, revoked_at FROM tokens WHERE id = :id"),
                {"id": token_id},
            ).one()
            assert row.kind == "api"
            assert row.token_hash == digest
            assert row.revoked_at is not None
    finally:
        command.upgrade(config, "head")
