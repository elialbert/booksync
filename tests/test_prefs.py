"""Preferences contract (§23): private keys, optional preconditions and the feed."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from booksync.auth.tokens import mint_token
from booksync.models import Device, SyncState, Token, UserPref
from booksync.sync import prefs as engine
from booksync.sync.prune import prune

PHONE = "device_type:phone"
TABLET = "device_type:tablet"


def change(key, value, scope="global", **fields):
    return {"key": key, "scope": scope, "value": value, **fields}


def patch(client, user, *changes, if_match=None, **body):
    headers = dict(user.headers)
    if if_match is not None:
        headers["If-Match"] = f'"{if_match}"'
    # ASCII JSON, so a test can also send an escaped lone surrogate.
    content = json.dumps({"changes": list(changes), **body})
    return client.patch("/v1/prefs", headers=headers, content=content)


def write(client, user, *changes, **options):
    response = patch(client, user, *changes, **options)
    assert response.status_code == 200, response.text
    return response.json()["prefs"]


def read(client, user, **params):
    response = client.get("/v1/prefs", headers=user.headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def values(document):
    return {(p["scope"], p["key"]): p.get("value") for p in document["prefs"]}


def pull(client, user, cursor=None, limit=500):
    params = {"limit": limit} | ({"cursor": cursor} if cursor else {})
    response = client.get("/v1/sync/changes", headers=user.headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def credential(db_engine, user, **token):
    """Another device and token of the same user."""
    with Session(db_engine) as session:
        device = Device(user_id=user.user_id, name="Other", platform="ios")
        session.add(device)
        session.flush()
        secret, row = mint_token(
            session, user_id=user.user_id, device_id=device.id, **token
        )
        session.commit()
        return SimpleNamespace(
            headers={"Authorization": f"Bearer {secret}"},
            user_id=user.user_id,
            token_id=row.id,
        )


@pytest.fixture
def user(library_users):
    return library_users[0]


@pytest.fixture
def tablet(db_engine, user):
    return credential(db_engine, user)


def test_prefs_are_private_to_their_user(client, library_users):
    # Both users share one tenant, so this also covers teammates.
    user, other = library_users
    write(client, user, change("reader.theme", "sepia"))
    assert read(client, other)["prefs"] == []
    assert [c for c in pull(client, other)["changes"] if c["type"] == "pref"] == []
    write(client, other, change("reader.theme", "dark", base_rev=0))
    write(client, other, change("reader.theme", None))
    assert values(read(client, user)) == {("global", "reader.theme"): "sepia"}


def test_scopes_hold_independent_values_of_one_key(client, user, tablet):
    written = write(
        client,
        user,
        change("reader.font_size", 16),
        change("reader.font_size", 18, PHONE),
        change("reader.font_size", 24, TABLET),
    )
    assert [p["value"] for p in written] == [16, 18, 24]
    assert len({p["rev"] for p in written}) == 3
    write(client, tablet, change("reader.font_size", None, TABLET))
    assert values(read(client, tablet)) == {
        ("global", "reader.font_size"): 16,
        (PHONE, "reader.font_size"): 18,
    }


def test_conflict_returns_current_values_and_writes_nothing(client, user, tablet):
    base = write(client, user, change("reader.theme", "light"))[0]["rev"]
    current = write(client, tablet, change("reader.theme", "dark", base_rev=base))[0]
    response = patch(
        client,
        user,
        change("reader.font_family", "Literata", base_rev=0),
        change("reader.theme", "sepia", base_rev=base),
    )
    assert response.status_code == 409, response.text
    problem = response.json()
    assert problem["code"] == "precondition_failed"
    assert problem["entity"] == {"prefs": [current]}
    assert current["value"] == "dark"
    assert problem["errors"] == [{"path": "changes[1]", "code": "conflict"}]
    assert values(read(client, user)) == {("global", "reader.theme"): "dark"}

    # The same value is no conflict, and the last writer is never stale.
    same = write(client, user, change("reader.theme", "dark", base_rev=base))
    assert same == [current]
    write(client, tablet, change("reader.theme", "black", base_rev=base))
    # Without a precondition the last write wins.
    write(client, user, change("reader.theme", "sepia"))
    assert values(read(client, tablet)) == {("global", "reader.theme"): "sepia"}


def test_if_match_is_the_default_base_revision(client, user, tablet):
    write(client, user, change("reader.theme", "light"))
    response = client.get("/v1/prefs", headers=user.headers)
    seen = response.json()["head_rev"]
    assert response.headers["etag"] == f'"{seen}"'
    current = write(client, tablet, change("reader.theme", "dark"))[0]
    # An unrelated key is unaffected by the theme change.
    write(client, user, change("tts.rate", 1.5), if_match=seen)
    stale = patch(client, user, change("reader.theme", "sepia"), if_match=seen)
    assert stale.status_code == 409
    assert stale.json()["entity"]["prefs"] == [current]
    write(
        client,
        user,
        change("reader.theme", "sepia", base_rev=current["rev"]),
        if_match=seen,
    )
    bad = client.patch(
        "/v1/prefs",
        headers={**user.headers, "If-Match": "soon"},
        json={"changes": [change("reader.theme", "dark")]},
    )
    assert bad.status_code == 400


def test_delete_is_a_tombstone_and_can_be_set_again(client, user, tablet):
    base = write(client, user, change("reader.theme", "dark"))[0]["rev"]
    deleted = write(client, user, change("reader.theme", None))[0]
    assert deleted == {
        "key": "reader.theme",
        "scope": "global",
        "rev": base + 1,
        "deleted": True,
    }
    assert read(client, user)["prefs"] == []
    assert read(client, user, since=base)["prefs"] == [deleted]
    # A stale edit sees the delete as a conflict.
    stale = patch(client, tablet, change("reader.theme", "sepia", base_rev=base))
    assert stale.status_code == 409
    assert stale.json()["entity"]["prefs"] == [deleted]
    assert write(client, user, change("reader.theme", None)) == [deleted]
    unknown = write(client, user, change("reader.unknown", None))[0]
    assert unknown["rev"] == 0 and unknown["deleted"] is True
    assert read(client, user)["head_rev"] == base + 1
    write(client, tablet, change("reader.theme", "sepia", base_rev=base + 1))
    assert values(read(client, user)) == {("global", "reader.theme"): "sepia"}


def test_incremental_fetch_since(client, user, db_engine):
    write(client, user, change("reader.theme", "dark"), change("tts.rate", 1))
    seen = read(client, user)["head_rev"]
    assert read(client, user, since=seen)["prefs"] == []
    write(client, user, change("tts.rate", 2))
    document = read(client, user, since=seen)
    assert values(document) == {("global", "tts.rate"): 2}
    assert document["head_rev"] == seen + 1
    ahead = client.get(
        "/v1/prefs", headers=user.headers, params={"since": seen + 2}
    ).json()
    assert (ahead["status"], ahead["reason"]) == (410, "epoch_changed")
    with Session(db_engine) as session:
        session.execute(update(SyncState).values(min_valid_rev=seen + 1))
        session.commit()
    pruned = client.get("/v1/prefs", headers=user.headers, params={"since": seen})
    assert (pruned.status_code, pruned.json()["reason"]) == (410, "pruned")
    assert len(read(client, user)["prefs"]) == 2


def test_change_feed_carries_prefs_and_tombstones(client, user, tablet):
    write(
        client,
        user,
        change("reader.theme", "dark"),
        change("reader.font_size", 18, PHONE),
        change("tts.rate", 1.25),
    )
    first = pull(client, tablet, limit=2)
    assert first["has_more"] is True
    second = pull(client, tablet, first["cursor"], limit=2)
    changes = first["changes"] + second["changes"]
    assert [c["type"] for c in changes] == ["pref"] * 3
    assert [(c["data"]["scope"], c["data"]["key"]) for c in changes] == [
        ("global", "reader.theme"),
        (PHONE, "reader.font_size"),
        ("global", "tts.rate"),
    ]
    assert len({c["id"] for c in changes}) == 3
    rest = read(client, user)["prefs"]
    assert [c["data"]["value"] for c in changes] == [p["value"] for p in rest]
    assert [c["rev"] for c in changes] == [p["rev"] for p in rest]

    assert pull(client, tablet, second["cursor"])["changes"] == []
    write(client, user, change("reader.theme", None))
    tombstone = pull(client, tablet, second["cursor"])["changes"]
    assert tombstone == [
        {
            "type": "pref",
            "id": changes[0]["id"],
            "rev": changes[-1]["rev"] + 1,
            "deleted": True,
            "data": {"key": "reader.theme", "scope": "global"},
        }
    ]


@pytest.mark.parametrize(
    "value",
    [True, 1, 1.0, 0, False, "", "\x00 é 📖", [], {}, {"b": [1, None], "a": 1e300}],
)
def test_values_round_trip_exactly(client, user, value):
    # `1 == True` in Python: switching between them must still be stored.
    write(client, user, change("app.value", 1))
    write(client, user, change("app.value", value))
    stored = read(client, user)["prefs"][0]["value"]
    assert stored == value and type(stored) is type(value)


@pytest.mark.parametrize(
    "bad",
    [
        change("theme", 1),
        change("Reader.theme", 1),
        change("reader.theme\n", 1),
        change("reader..theme", 1),
        change("r." + "a" * (engine.MAX_PREF_KEY_LENGTH - 1), 1),
        change("reader.theme", 1, "phone"),
        change("reader.theme", 1, "device_type:"),
        change("reader.theme", 1, "device_type:" + "a" * 33),
        change("reader.theme", "a" * (engine.MAX_PREF_VALUE_BYTES - 1)),
        change("reader.theme", "é" * (engine.MAX_PREF_VALUE_BYTES // 2)),
        change("reader.theme", "\ud800"),
        change("reader.theme", 1, base_rev=-1),
        change("reader.theme", 1, base_rev="1"),
        change("reader.theme", 1, extra=1),
        {"key": "reader.theme", "scope": "global"},
        {"key": "reader.theme", "value": 1},
    ],
)
def test_invalid_changes_write_nothing(client, user, bad):
    response = patch(client, user, change("tts.rate", 1), bad)
    assert response.status_code == 422, response.text
    assert read(client, user)["prefs"] == []


def test_value_bounds_are_inclusive(client, user):
    def nested(depth):
        value = 1
        for _ in range(depth):
            value = [value]
        return value

    write(
        client,
        user,
        change("r." + "a" * (engine.MAX_PREF_KEY_LENGTH - 2), 1),
        change("reader.long", "a" * (engine.MAX_PREF_VALUE_BYTES - 2)),
        change("reader.deep", nested(engine.MAX_PREF_VALUE_DEPTH)),
    )
    deep = change("reader.deep", nested(engine.MAX_PREF_VALUE_DEPTH + 1))
    assert patch(client, user, deep).status_code == 422
    assert patch(client, user).status_code == 422
    infinite = client.patch(
        "/v1/prefs",
        headers=user.headers,
        content='{"changes":[{"key":"a.b","scope":"global","value":1e999}]}',
    )
    assert infinite.status_code == 422


def test_pref_count_limit(client, library_users, monkeypatch):
    user, other = library_users
    monkeypatch.setattr(engine, "MAX_PREFS_PER_USER", 2)
    write(client, user, change("a.one", 1), change("a.one", 1, PHONE))
    response = patch(client, user, change("a.one", 2), change("a.two", 1))
    assert response.status_code == 422
    assert response.json()["code"] == "pref_limit_reached"
    assert values(read(client, user))[("global", "a.one")] == 1
    # Replacing within the limit works, and limits are per user.
    write(client, user, change("a.two", 1), change("a.one", None))
    write(client, user, change("a.two", 2))
    write(client, other, change("a.one", 1), change("a.two", 1))


@pytest.mark.parametrize(
    "key", ["reader.keep_awake", "reader.brightness", "display.ios.screen_brightness"]
)
@pytest.mark.parametrize("value", [1, None])
def test_client_local_keys_are_rejected(client, user, key, value):
    response = patch(client, user, change("tts.rate", 1), change(key, value, PHONE))
    assert response.status_code == 422
    assert response.json()["code"] == "validation_failed"
    assert response.json()["errors"] == [
        {"path": "changes[1].key", "code": "never_synced"}
    ]
    assert read(client, user)["prefs"] == []


def test_repeated_key_is_rejected(client, user):
    response = patch(client, user, change("a.one", 1), change("a.one", 2))
    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"path": "changes[1].key", "code": "duplicate"}
    ]


def test_writes_from_another_epoch_are_refused(client, user):
    epoch = read(client, user)["epoch"]
    write(client, user, change("a.one", 1, base_rev=0), epoch=epoch)
    for options in ({"epoch": "older"}, {"if_match": 99}):
        response = patch(client, user, change("a.one", 2), **options)
        assert response.status_code == 410
        assert response.json()["reason"] == "epoch_changed"
    assert values(read(client, user)) == {("global", "a.one"): 1}


def test_prefs_authorization(client, user, db_engine):
    assert client.get("/v1/prefs").status_code == 401
    assert client.patch("/v1/prefs", json={"changes": []}).status_code == 401
    reader = credential(db_engine, user, kind="api", scopes=["read"])
    assert read(client, reader)["prefs"] == []
    denied = patch(client, reader, change("a.one", 1))
    assert (denied.status_code, denied.json()["code"]) == (403, "insufficient_scope")
    writer = credential(db_engine, user, kind="api", scopes=["write"])
    write(client, writer, change("a.one", 1))
    denied = client.get("/v1/prefs", headers=writer.headers)
    assert denied.status_code == 403
    agent = credential(db_engine, user, kind="agent")
    assert client.get("/v1/prefs", headers=agent.headers).status_code == 403
    assert patch(client, agent, change("a.one", 2)).status_code == 403


def test_write_rechecks_revocation_under_the_lock(
    client, user, tablet, db_engine, monkeypatch
):
    lock = engine.lock_sync_state

    def revoke_then_lock(session):
        with Session(db_engine) as other:
            other.get(Token, tablet.token_id).revoked_at = datetime.now(UTC)
            other.commit()
        lock(session)

    monkeypatch.setattr(engine, "lock_sync_state", revoke_then_lock)
    assert patch(client, tablet, change("a.one", 1)).status_code == 401
    assert read(client, user)["prefs"] == []


def test_old_tombstones_are_pruned(client, user, db_engine):
    write(client, user, change("a.one", 1), change("a.two", 1))
    deleted = write(client, user, change("a.one", None))[0]["rev"]
    cursor = pull(client, user)["cursor"]
    write(client, user, change("a.two", None))
    old = datetime.now(UTC) - timedelta(days=400)
    with Session(db_engine) as session:
        session.execute(
            update(UserPref).where(UserPref.key == "a.one").values(deleted_at=old)
        )
        session.commit()
        assert prune(session, client.app.state.settings)["user_prefs"] == 1
        assert session.get(SyncState, 1).min_valid_rev == deleted
    assert len(pull(client, user, cursor)["changes"]) == 1


def test_migration_round_trip(client, user, db_engine):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from test_migrations import ALEMBIC_INI

    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0013_collections")
    try:
        with db_engine.connect() as connection:
            assert "user_prefs" not in inspect(connection).get_table_names()
    finally:
        command.upgrade(config, "head")
    write(client, user, change("a.one", 1))
