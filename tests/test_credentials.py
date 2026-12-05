import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.users import create_user
from booksync.models import Device, Token


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def login(client: TestClient, username: str = "eli", device_id: str | None = None):
    response = client.post(
        "/v1/auth/login",
        json={
            "username": username,
            "password": "password",
            "device": {"id": device_id, "name": "Phone", "platform": "ios"},
        },
    )
    assert response.status_code == 200
    return response.json()


@pytest.fixture
def owner(client: TestClient, db_engine: Engine) -> dict:
    with Session(db_engine) as session:
        create_user(session, "eli", "password")
        create_user(session, "other", "password")
        session.commit()
    return login(client)


def test_device_list_rename_and_current(client: TestClient, owner: dict) -> None:
    second = login(client)
    login(client, "other")
    headers = bearer(owner["token"])
    response = client.get("/v1/devices", headers=headers)
    assert response.status_code == 200
    devices = {device["id"]: device for device in response.json()}
    assert set(devices) == {owner["device_id"], second["device_id"]}
    assert devices[owner["device_id"]]["current"] is True
    assert devices[second["device_id"]]["current"] is False
    assert devices[owner["device_id"]]["last_pull_rev"] == 0
    assert devices[owner["device_id"]]["created_at"].endswith("Z")
    response = client.patch(
        f"/v1/devices/{second['device_id'].upper()}",
        json={"name": "Tablet", "platform": "agent", "ignored": True},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["name"] == "Tablet"
    assert response.json()["platform"] == "ios"
    assert response.json()["id"] == second["device_id"]
    assert response.json()["current"] is False
    assert client.get("/v1/devices", headers=headers).json()[1]["name"] == "Tablet"


@pytest.mark.parametrize("current", [False, True])
def test_revoke_device_revokes_all_tokens(
    client: TestClient, db_engine: Engine, owner: dict, current: bool
) -> None:
    target = owner if current else login(client)
    reused = login(client, device_id=target["device_id"])
    independent = login(client)
    headers = bearer(independent["token"])
    revoker = bearer(owner["token"]) if current else headers
    path = f"/v1/devices/{target['device_id']}"
    assert client.delete(path, headers=revoker).status_code == 204
    for token in (target, reused):
        response = client.get("/v1/me", headers=bearer(token["token"]))
        assert response.status_code == 401
        assert response.json()["code"] == "token_revoked"
    assert client.get("/v1/me", headers=headers).status_code == 200
    with Session(db_engine) as session:
        device = session.get(Device, UUID(target["device_id"]))
        revoked_at = device.revoked_at
        assert revoked_at is not None
        tokens = session.scalars(select(Token).where(Token.device_id == device.id))
        assert all(token.revoked_at == revoked_at for token in tokens)
    # Repeated revocation keeps the original timestamps and retained history row.
    assert client.delete(path, headers=headers).status_code == 204
    devices = client.get("/v1/devices", headers=headers).json()
    assert any(d["id"] == target["device_id"] and d["revoked_at"] for d in devices)
    with Session(db_engine) as session:
        assert session.get(Device, UUID(target["device_id"])).revoked_at == revoked_at


def test_create_list_and_revoke_tokens(
    client: TestClient, db_engine: Engine, owner: dict, caplog: pytest.LogCaptureFixture
) -> None:
    headers = bearer(owner["token"])
    login(client, "other")
    response = client.post("/v1/tokens", json={"name": "notes agent"}, headers=headers)
    assert response.status_code == 201
    assert response.headers["Cache-Control"] == "no-store"
    created = response.json()
    assert created["scopes"] == ["read"]
    assert created["expires_at"] is None
    assert created["prefix"] == created["token"][:8]
    with Session(db_engine) as session:
        token = session.get(Token, UUID(created["id"]))
        assert token.kind == "api"
        assert token.name == "notes agent"
        assert token.token_hash == hashlib.sha256(created["token"].encode()).digest()
        assert created["token"] not in vars(token).values()
        device = session.get(Device, token.device_id)
        assert device.user_id == token.user_id == UUID(owner["user"]["id"])
        assert device.id != UUID(owner["device_id"])
        assert device.platform == "agent"
        assert device.name == "notes agent"
    agent_headers = bearer(created["token"])
    assert client.get("/v1/me", headers=agent_headers).status_code == 200
    response = client.get("/v1/tokens", headers=agent_headers)
    assert response.status_code == 200
    listed = response.json()
    assert {t["id"] for t in listed} == {owner["token_id"], created["id"]}
    assert {t["kind"] for t in listed} == {"device", "api"}
    assert all("token" not in t and "token_hash" not in t for t in listed)
    assert created["token"] not in response.text + caplog.text
    assert (
        client.delete(f"/v1/tokens/{created['id']}", headers=headers).status_code == 204
    )
    response = client.get("/v1/me", headers=agent_headers)
    assert response.status_code == 401
    assert response.json()["code"] == "token_revoked"
    assert (
        client.delete(f"/v1/tokens/{created['id']}", headers=headers).status_code == 204
    )
    # Revoking a token does not revoke its device.
    with Session(db_engine) as session:
        assert session.get(Device, UUID(created["device_id"])).revoked_at is None
    response = client.get("/v1/tokens", headers=headers)
    assert next(t for t in response.json() if t["id"] == created["id"])["revoked_at"]


def test_revoke_single_device_token(client: TestClient, owner: dict) -> None:
    reused = login(client, device_id=owner["device_id"])
    headers = bearer(reused["token"])
    assert (
        client.delete(f"/v1/tokens/{owner['token_id']}", headers=headers).status_code
        == 204
    )
    assert client.get("/v1/me", headers=bearer(owner["token"])).status_code == 401
    assert client.get("/v1/me", headers=headers).status_code == 200
    assert (
        client.delete(f"/v1/tokens/{reused['token_id']}", headers=headers).status_code
        == 204
    )
    assert client.get("/v1/me", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "scopes,code", [(["read"], "insufficient_scope"), (["read", "write"], "forbidden")]
)
def test_api_tokens_cannot_manage_credentials(
    client: TestClient, owner: dict, scopes: list[str], code: str
) -> None:
    created = client.post(
        "/v1/tokens",
        json={"name": "agent", "scopes": scopes},
        headers=bearer(owner["token"]),
    ).json()
    headers = bearer(created["token"])
    responses = [
        client.patch(
            f"/v1/devices/{owner['device_id']}",
            json={"name": "Changed"},
            headers=headers,
        ),
        client.delete(f"/v1/devices/{owner['device_id']}", headers=headers),
        client.delete(f"/v1/tokens/{owner['token_id']}", headers=headers),
        client.post("/v1/tokens", json={"name": "nested"}, headers=headers),
    ]
    for response in responses:
        assert response.status_code == 403
        assert response.json()["code"] == code
    assert client.get("/v1/me", headers=bearer(owner["token"])).status_code == 200


def test_requested_scopes_cannot_exceed_caller(
    client: TestClient, db_engine: Engine, owner: dict
) -> None:
    with Session(db_engine) as session:
        session.get(Token, UUID(owner["token_id"])).scopes = ["write"]
        session.commit()
    headers = bearer(owner["token"])
    response = client.post("/v1/tokens", json={"name": "agent"}, headers=headers)
    assert response.status_code == 403
    assert response.json()["code"] == "insufficient_scope"
    response = client.post(
        "/v1/tokens", json={"name": "agent", "scopes": ["write"]}, headers=headers
    )
    assert response.status_code == 201
    for path in ("/v1/devices", "/v1/tokens"):
        assert client.get(path, headers=headers).json()["code"] == "insufficient_scope"
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 2
        assert session.scalar(select(func.count()).select_from(Device)) == 2


@pytest.mark.parametrize("foreign", [True, False])
def test_other_users_and_missing_ids_return_404(
    client: TestClient, owner: dict, foreign: bool
) -> None:
    other = login(client, "other")
    device_id = other["device_id"] if foreign else str(uuid4())
    token_id = other["token_id"] if foreign else str(uuid4())
    headers = bearer(owner["token"])
    responses = [
        client.patch(
            f"/v1/devices/{device_id}", json={"name": "Changed"}, headers=headers
        ),
        client.delete(f"/v1/devices/{device_id}", headers=headers),
        client.delete(f"/v1/tokens/{token_id}", headers=headers),
    ]
    for response in responses:
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
    assert client.get("/v1/me", headers=bearer(other["token"])).status_code == 200


@pytest.mark.parametrize("days", [-1, 0, 1])
def test_token_expiry(
    client: TestClient, db_engine: Engine, owner: dict, days: int
) -> None:
    expiry = datetime.now(UTC) + timedelta(days=days)
    response = client.post(
        "/v1/tokens",
        json={"name": "temporary", "expires_at": expiry.isoformat()},
        headers=bearer(owner["token"]),
    )
    if days <= 0:
        assert response.status_code == 422
        assert response.json()["code"] == "validation_failed"
        assert response.json()["errors"][0]["path"] == "expires_at"
        with Session(db_engine) as session:
            assert session.scalar(select(func.count()).select_from(Token)) == 1
            assert session.scalar(select(func.count()).select_from(Device)) == 1
        return
    assert response.status_code == 201
    created = response.json()
    assert created["expires_at"].endswith("Z")
    assert datetime.fromisoformat(created["expires_at"]) == expiry
    response = client.get("/v1/me", headers=bearer(created["token"]))
    assert response.status_code == 200


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"name": ""},
        {"name": "x" * 256},
        {"name": "agent", "scopes": ["admin"]},
        {"name": "agent", "scopes": []},
        {"name": "agent", "expires_at": "2027-01-01T00:00:00"},
        {"name": "agent", "expires_at": "9999-12-31T23:59:59-23:00"},
        {"name": "agent", "expires_at": "0001-01-01T00:00:00+23:00"},
    ],
)
def test_invalid_token_input_has_no_side_effects(
    client: TestClient, db_engine: Engine, owner: dict, data: dict
) -> None:
    response = client.post("/v1/tokens", json=data, headers=bearer(owner["token"]))
    assert response.status_code == 422
    assert response.json()["code"] == "validation_failed"
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Token)) == 1
        assert session.scalar(select(func.count()).select_from(Device)) == 1


@pytest.mark.parametrize("name", ["", "x" * 256])
def test_invalid_device_name(client: TestClient, owner: dict, name: str) -> None:
    response = client.patch(
        f"/v1/devices/{owner['device_id']}",
        json={"name": name},
        headers=bearer(owner["token"]),
    )
    assert response.status_code == 422


def test_management_requires_authentication(client: TestClient) -> None:
    device = str(uuid4())
    for response in (
        client.get("/v1/devices"),
        client.get("/v1/tokens"),
        client.post("/v1/tokens", json={"name": "agent"}),
        client.patch(f"/v1/devices/{device}", json={"name": "Changed"}),
        client.delete(f"/v1/devices/{device}"),
        client.delete(f"/v1/tokens/{device}"),
    ):
        assert response.status_code == 401
