import base64
import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booksync.auth import passwords, tokens
from booksync.auth.dependencies import Principal, require_scope
from booksync.auth.users import create_user
from booksync.models import Device, SyncState, Token, User

PASSWORD = "correct horse battery staple"


@pytest.fixture
def user_id(db_engine: Engine) -> UUID:
    with Session(db_engine) as session:
        user = create_user(session, "Eli", PASSWORD)
        session.commit()
        return user.id


def login(client: TestClient, **overrides: object):
    data = {
        "username": "eLI",
        "password": PASSWORD,
        "device": {"name": "Phone", "platform": "ios", "client_version": "reader/1"},
    }
    data.update(overrides)
    return client.post("/v1/auth/login", json=data)


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def test_shared_sync_state_and_unique_username(
    db_engine: Engine, user_id: UUID
) -> None:
    with Session(db_engine) as session:
        state = session.get(SyncState, 1)
        assert state is not None
        assert (state.head_rev, state.min_valid_rev) == (0, 0)
        assert re.fullmatch(r"[0-9a-f]{32}", state.epoch)
        epoch = state.epoch
        create_user(session, "Other", PASSWORD)
        session.commit()
        assert session.scalar(select(func.count()).select_from(SyncState)) == 1
        assert session.get(SyncState, 1).epoch == epoch
        session.delete(session.get(User, user_id))
        session.commit()
        assert session.get(SyncState, 1).epoch == epoch
        create_user(session, "Eli", PASSWORD)
        session.commit()
        assert session.scalar(select(func.count()).select_from(SyncState)) == 1
        with pytest.raises(IntegrityError) as error:
            create_user(session, "ELI", PASSWORD)
        assert PASSWORD not in str(error.value)
        assert session.bind.hide_parameters
        session.rollback()
        assert "is_admin" not in User.__table__.columns


@pytest.mark.parametrize("username", [" eli", "eli ", "\teli", "eli\n", " ", ""])
def test_create_user_rejects_surrounding_whitespace(
    db_engine: Engine, username: str
) -> None:
    with Session(db_engine) as session:
        with pytest.raises(ValueError, match="Username"):
            create_user(session, username, PASSWORD)
        assert session.scalar(select(func.count()).select_from(User)) == 0


@pytest.mark.parametrize("outcome", ["success", "wrong_password", "disabled"])
def test_login_upgrades_password_hash_only_on_success(
    client: TestClient, db_engine: Engine, user_id: UUID, outcome: str
) -> None:
    from argon2 import PasswordHasher

    old_hash = PasswordHasher(time_cost=1).hash(PASSWORD)
    with Session(db_engine) as session:
        user = session.get(User, user_id)
        user.password_hash = old_hash
        if outcome == "disabled":
            user.disabled_at = datetime.now(UTC)
        session.commit()
    with patch.object(passwords, "_hasher", wraps=passwords._hasher) as hasher:
        response = login(
            client, password="wrong" if outcome == "wrong_password" else PASSWORD
        )
    with Session(db_engine) as session:
        stored_hash = session.get(User, user_id).password_hash
    if outcome == "success":
        assert response.status_code == 200
        hasher.check_needs_rehash.assert_called_once_with(old_hash)
        assert stored_hash != old_hash
        assert not passwords._hasher.check_needs_rehash(stored_hash)
        assert passwords.verify_password(PASSWORD, stored_hash)
    else:
        assert response.status_code == 401
        hasher.check_needs_rehash.assert_not_called()
        assert stored_hash == old_hash


def test_login_and_me(
    client: TestClient,
    db_engine: Engine,
    user_id: UUID,
    caplog: pytest.LogCaptureFixture,
) -> None:
    response = login(client, ignored="forward compatible")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    result = response.json()
    assert result["user"] == {"id": str(user_id), "username": "Eli"}
    assert result["scopes"] == ["read", "write"]
    secret = result["token"]
    assert re.fullmatch(r"bks_[A-Z2-7]{52}", secret)
    assert len(base64.b32decode(secret[4:] + "====")) == 32
    with Session(db_engine) as session:
        token = session.get(Token, UUID(result["token_id"]))
        assert token.token_hash == hashlib.sha256(secret.encode()).digest()
        assert token.prefix == secret[:8]
        assert token.kind == "device"
        assert not any(value == secret for value in vars(token).values())
        user = session.get(User, user_id)
        assert user.password_hash.startswith("$argon2id$")
        assert passwords.verify_password(PASSWORD, user.password_hash)
    with patch.object(
        tokens.hmac, "compare_digest", wraps=tokens.hmac.compare_digest
    ) as compare:
        me = client.get("/v1/me", headers=bearer(secret))
    compare.assert_called_once()
    assert me.status_code == 200
    assert me.json()["user"] == result["user"]
    assert me.json()["scopes"] == result["scopes"]
    assert me.json()["device"]["id"] == result["device_id"]
    assert me.json()["device"]["name"] == "Phone"
    assert me.json()["device"]["created_at"].endswith("Z")
    assert "password" not in me.text and "token" not in me.text
    assert secret not in caplog.text and PASSWORD not in caplog.text


@pytest.mark.parametrize("state", ["wrong_password", "unknown", "disabled"])
def test_invalid_credentials_still_hash(
    client: TestClient, db_engine: Engine, user_id: UUID, state: str
) -> None:
    if state == "disabled":
        with Session(db_engine) as session:
            session.get(User, user_id).disabled_at = datetime.now(UTC)
            session.commit()
    with patch.object(passwords, "_hasher", wraps=passwords._hasher) as hasher:
        response = login(
            client,
            username="unknown" if state == "unknown" else "eli",
            password="bad" if state == "wrong_password" else PASSWORD,
        )
    hasher.verify.assert_called_once()
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert response.headers["Content-Type"] == "application/problem+json"
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 0
        assert session.scalar(select(func.count()).select_from(Device)) == 0


def test_device_reuse_keeps_old_token(
    client: TestClient, db_engine: Engine, user_id: UUID
) -> None:
    first = login(client).json()
    second = login(
        client,
        device={
            "id": first["device_id"].upper(),
            "name": "Renamed",
            "platform": "android",
            "client_version": "reader/2",
        },
    ).json()
    assert second["device_id"] == first["device_id"]
    assert second["token_id"] != first["token_id"]
    assert second["token"] != first["token"]
    me = client.get("/v1/me", headers=bearer(first["token"]))
    assert me.status_code == 200
    assert me.json()["device"]["name"] == "Renamed"
    assert me.json()["device"]["platform"] == "android"
    assert me.json()["device"]["client_version"] == "reader/2"
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Device)) == 1
        assert session.scalar(select(func.count()).select_from(Token)) == 2


@pytest.mark.parametrize("device_state", ["other_user", "revoked", "unknown"])
def test_ineligible_device_id_creates_new_device(
    client: TestClient, db_engine: Engine, user_id: UUID, device_state: str
) -> None:
    device_id = uuid4()
    if device_state != "unknown":
        with Session(db_engine) as session:
            owner_id = user_id
            if device_state == "other_user":
                owner_id = create_user(session, "Other", PASSWORD).id
            session.add(
                Device(
                    id=device_id,
                    user_id=owner_id,
                    name="Untouched",
                    platform="web",
                    revoked_at=datetime.now(UTC) if device_state == "revoked" else None,
                )
            )
            session.commit()
    response = login(
        client, device={"id": str(device_id), "name": "New", "platform": "ios"}
    )
    assert response.status_code == 200
    assert response.json()["device_id"] != str(device_id)
    with Session(db_engine) as session:
        if device_state != "unknown":
            assert session.get(Device, device_id).name == "Untouched"


def test_logout_revokes_only_calling_token(
    client: TestClient, db_engine: Engine, user_id: UUID
) -> None:
    first, second = login(client).json(), login(client).json()
    response = client.post("/v1/auth/logout", headers=bearer(first["token"]))
    assert response.status_code == 204
    assert response.content == b""
    assert (
        client.get("/v1/me", headers=bearer(first["token"])).json()["code"]
        == "token_revoked"
    )
    assert client.get("/v1/me", headers=bearer(second["token"])).status_code == 200
    with Session(db_engine) as session:
        assert session.get(Token, UUID(first["token_id"])).revoked_at is not None


@pytest.mark.parametrize(
    "header,code",
    [
        (None, "unauthenticated"),
        ("Basic secret", "unauthenticated"),
        ("Bearer", "unauthenticated"),
        ("Bearer wrong", "invalid_token"),
        ("Bearer bks_" + "A" * 52, "invalid_token"),
    ],
)
def test_missing_and_invalid_tokens(
    client: TestClient, header: str | None, code: str
) -> None:
    response = client.get("/v1/me", headers={"Authorization": header} if header else {})
    assert response.status_code == 401
    assert response.json()["code"] == code
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "state,code",
    [
        ("revoked", "token_revoked"),
        ("device_revoked", "token_revoked"),
        ("expired", "token_expired"),
        ("disabled", "user_disabled"),
    ],
)
def test_token_rejection(
    client: TestClient, db_engine: Engine, user_id: UUID, state: str, code: str
) -> None:
    result = login(client).json()
    with Session(db_engine) as session:
        token = session.get(Token, UUID(result["token_id"]))
        if state == "revoked":
            token.revoked_at = datetime.now(UTC)
        elif state == "device_revoked":
            session.get(Device, token.device_id).revoked_at = datetime.now(UTC)
        elif state == "expired":
            token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        else:
            session.get(User, user_id).disabled_at = datetime.now(UTC)
        session.commit()
    for path, method in (("/v1/me", client.get), ("/v1/auth/logout", client.post)):
        response = method(path, headers=bearer(result["token"]))
        assert response.status_code == 401
        assert response.json()["code"] == code


def test_scopes_and_principal(
    client: TestClient, db_engine: Engine, user_id: UUID
) -> None:
    @client.app.post("/write-probe")
    def probe(principal: Annotated[Principal, Depends(require_scope("write"))]) -> dict:
        return {
            "user": str(principal.user.id),
            "kind": principal.token_kind,
            "scopes": principal.scopes,
        }

    result = login(client).json()
    headers = bearer(result["token"])
    assert client.post("/write-probe", headers=headers).json() == {
        "user": str(user_id),
        "kind": "device",
        "scopes": ["read", "write"],
    }
    with Session(db_engine) as session:
        token = session.get(Token, UUID(result["token_id"]))
        token.scopes = ["read"]
        token.kind = "api"
        token.expires_at = datetime.now(UTC) + timedelta(days=1)
        session.commit()
    assert client.get("/v1/me", headers=headers).status_code == 200
    response = client.post("/write-probe", headers=headers)
    assert response.status_code == 403
    assert response.json()["code"] == "insufficient_scope"
    # A read-only token can still relinquish its own credential.
    assert client.post("/v1/auth/logout", headers=headers).status_code == 204


def test_activity_is_throttled(
    client: TestClient, db_engine: Engine, user_id: UUID
) -> None:
    result = login(client).json()
    token_id, device_id = UUID(result["token_id"]), UUID(result["device_id"])
    headers = bearer(result["token"])

    def activity():
        with Session(db_engine) as session:
            return (
                session.get(Token, token_id).last_used_at,
                session.get(Device, device_id).last_seen_at,
            )

    original = activity()
    assert all(original)
    client.get("/v1/me", headers=headers)
    login(client, device={"id": str(device_id), "name": "Phone", "platform": "ios"})
    assert activity() == original
    old = datetime.now(UTC) - timedelta(minutes=2)
    with Session(db_engine) as session:
        session.get(Token, token_id).last_used_at = old
        session.get(Device, device_id).last_seen_at = None
        session.commit()
    client.get("/v1/me", headers=headers)
    refreshed = activity()
    assert all(value > old for value in refreshed)
    client.get("/v1/me", headers=headers)
    assert activity() == refreshed


def test_token_cannot_bind_to_another_users_device(
    db_engine: Engine, user_id: UUID
) -> None:
    with Session(db_engine) as session:
        other = create_user(session, "Other", PASSWORD)
        device = Device(user_id=other.id, name="Other", platform="web")
        session.add(device)
        session.flush()
        secret, token = tokens.mint_token(session, user_id=user_id, device_id=device.id)
        with pytest.raises(IntegrityError) as error:
            session.flush()
        assert secret not in str(error.value)
        assert token.token_hash.hex() not in str(error.value)


def test_login_validation_does_not_echo_secrets(client: TestClient) -> None:
    secret = "invalid-device-secret"
    response = login(client, password=secret, device={"id": secret})
    assert response.status_code == 422
    assert secret not in response.text


def test_concurrent_activity_updates_only_once(
    client: TestClient,
    db_engine: Engine,
    user_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    from sqlalchemy import event

    from booksync.auth import dependencies

    result = login(client).json()
    with Session(db_engine) as session:
        session.get(Token, UUID(result["token_id"])).last_used_at = None
        session.get(Device, UUID(result["device_id"])).last_seen_at = None
        session.commit()
    barrier, lock = Barrier(2), Lock()
    resolve = dependencies.resolve_token
    updates = {"tokens": 0, "devices": 0}

    def resolve_together(session, secret):
        resolved = resolve(session, secret)
        barrier.wait(timeout=5)
        return resolved

    def count_updates(conn, cursor, statement, parameters, context, executemany):
        for table in updates:
            if statement.startswith(f"UPDATE {table} "):
                with lock:
                    updates[table] += cursor.rowcount

    monkeypatch.setattr(dependencies, "resolve_token", resolve_together)
    engine = client.app.state.engine
    event.listen(engine, "after_cursor_execute", count_updates)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(
                    lambda _: client.get("/v1/me", headers=bearer(result["token"])),
                    range(2),
                )
            )
        assert [response.status_code for response in responses] == [200, 200]
        assert updates == {"tokens": 1, "devices": 1}
    finally:
        event.remove(engine, "after_cursor_execute", count_updates)
