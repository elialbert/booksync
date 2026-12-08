"""Collections contract: private rows, incremental merging and retry safety."""

from uuid import UUID, uuid4, uuid5

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.models import SyncState


def upload(client, user, epub_factory, title):
    response = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("book.epub", epub_factory(title), "application/epub+zip")},
    )
    assert response.status_code == 201, response.text
    return response.json()["book"]["id"]


def create(client, user, name="To Read", **fields):
    return client.post(
        "/v1/collections", headers=user.headers, json={"name": name, **fields}
    )


def ops(client, user, collection, items, op_id=None):
    return client.post(
        f"/v1/collections/{collection}/members/ops",
        headers=user.headers,
        json={"op_id": op_id or str(uuid4()), "ops": items},
    )


def push(client, user, *items, epoch=None):
    body = {"ops": list(items)}
    if epoch is not None:
        body["epoch"] = epoch
    response = client.post("/v1/sync/push", headers=user.headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()["results"]


def operation(kind, action, **kwargs):
    return dict(op_id=str(uuid4()), type=kind, action=action, base_rev=0, **kwargs)


def test_rest_order_retry_cas_etag(client, library_users, epub_factory):
    user = library_users[0]
    a, b, c = [upload(client, user, epub_factory, title) for title in "ABC"]
    response = create(client, user, "  To Read  ", book_ids=[a, b])
    assert response.status_code == 201, response.text
    collection = response.json()
    key = collection["id"]
    path = f"/v1/collections/{key}"
    initial = client.get(path, headers=user.headers)
    assert [m["book_id"] for m in initial.json()["members"]] == [a, b]
    op_id = str(uuid4())
    items = [
        {"op": "remove", "book_id": b},
        {"op": "add", "book_id": c},
        {"op": "move", "book_id": a, "at": "start"},
    ]
    response = ops(client, user, key, items, op_id)
    assert response.status_code == 200, response.text
    assert response.json()["book_ids"] == [a, c]
    assert [r["changed"] for r in response.json()["results"]] == [True, True, False]
    current = client.get(path, headers=user.headers)
    assert current.headers["etag"] != initial.headers["etag"]
    assert current.json()["rev"] == collection["rev"]
    assert current.json()["members_rev"] > collection["members_rev"]
    assert ops(client, user, key, [{"op": "remove", "book_id": c}]).status_code == 200
    replay = ops(client, user, key, items, op_id)
    assert replay.json() == {**response.json(), "replayed": True}
    assert [
        m["book_id"] for m in client.get(path, headers=user.headers).json()["members"]
    ] == [a]
    assert ops(client, user, key, items[:-1], op_id).json()["code"] == "op_id_reused"
    stale = client.put(
        path + "/members",
        headers=user.headers,
        json={"base_members_rev": 0, "book_ids": [b, a]},
    )
    assert stale.status_code == 409
    assert stale.json()["entity"]["book_ids"] == [a]
    same = client.put(
        path + "/members",
        headers=user.headers,
        json={"base_members_rev": 0, "book_ids": [a]},
    )
    assert same.status_code == 200
    assert client.delete(path, headers=user.headers).status_code == 204
    assert client.delete(path, headers=user.headers).status_code == 204
    assert client.get(path, headers=user.headers).status_code == 404
    assert ops(client, user, key, items, op_id).status_code == 410


def test_private_and_tenant_isolation(client, library_users, epub_factory, db_engine):
    from booksync.models import Tenant, User

    user, other = library_users
    book = upload(client, user, epub_factory, "Private")
    key = create(client, user, book_ids=[book]).json()["id"]
    path = f"/v1/collections/{key}"
    for method, suffix, body in [
        ("GET", "", None),
        ("PATCH", "", {"name": "steal"}),
        ("DELETE", "", None),
        ("PUT", "/members", {"base_members_rev": 0, "book_ids": []}),
        (
            "POST",
            "/members/ops",
            {"op_id": str(uuid4()), "ops": [{"op": "add", "book_id": book}]},
        ),
    ]:
        response = client.request(
            method, path + suffix, headers=other.headers, json=body
        )
        assert response.status_code == 404, response.text
    assert (
        client.get("/v1/collections", headers=other.headers).json()["collections"] == []
    )
    with Session(db_engine) as session:
        tenant = Tenant(name="elsewhere", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        session.get(User, other.user_id).tenant_id = tenant.id
        session.commit()
    foreign = upload(client, other, epub_factory, "Foreign")
    for action in ["add", "move", "remove"]:
        item = {"op": action, "book_id": foreign}
        if action == "move":
            item["at"] = "start"
        response = ops(client, user, key, [item])
        assert response.status_code == (200 if action == "remove" else 404), (
            response.text
        )
        if action == "remove":
            assert response.json()["results"][0]["changed"] is False
        result = push(
            client,
            user,
            operation(
                "collection_member",
                action,
                collection_id=key,
                book_id=foreign,
                fields={} if action == "remove" else {"position": "V"},
            ),
        )[0]
        assert result["status"] == ("applied" if action == "remove" else "gone")
        if action == "remove":
            assert result["rev"] == 0
    assert create(client, user, "bad", book_ids=[foreign]).status_code == 404


def test_sync_lww_feed_and_delete_wins(client, library_users, epub_factory, db_engine):
    user = library_users[0]
    book = upload(client, user, epub_factory, "A")
    key = str(uuid4())
    first = operation("collection", "upsert", id=key, fields={"name": "Read"})
    result = push(client, user, first)[0]
    assert result["status"] == "applied"
    assert push(client, user, first)[0]["replayed"]
    duplicate = push(
        client,
        user,
        operation("collection", "upsert", id=str(uuid4()), fields={"name": "READ"}),
    )[0]
    assert duplicate["status"] == "merged"
    assert duplicate["entity"]["data"]["name"] == "READ (2)"
    from types import SimpleNamespace

    from booksync.auth.tokens import mint_token
    from booksync.models import Device

    with Session(db_engine) as session:
        second_device = Device(user_id=user.user_id, name="Second", platform="ios")
        session.add(second_device)
        session.flush()
        secret, _ = mint_token(
            session, user_id=user.user_id, device_id=second_device.id
        )
        session.commit()
    second = SimpleNamespace(headers={"Authorization": f"Bearer {secret}"})
    conflict = push(
        client,
        second,
        operation("collection", "upsert", id=key, fields={"name": "Changed"}),
    )[0]
    assert conflict["status"] == "conflict"

    def member(action, position="V"):
        return operation(
            "collection_member",
            action,
            collection_id=key,
            book_id=book,
            fields={} if action == "remove" else {"position": position},
        )

    assert push(client, user, member("add"))[0]["status"] == "applied"
    cursor = client.get("/v1/sync/changes", headers=user.headers).json()["cursor"]
    assert push(client, user, member("move", "B"))[0]["status"] == "applied"
    assert push(client, user, member("remove"))[0]["status"] == "applied"
    assert push(client, user, member("move"))[0]["status"] == "gone"
    page = client.get(
        "/v1/sync/changes", headers=user.headers, params={"cursor": cursor}
    ).json()
    tombstone = next(c for c in page["changes"] if c["type"] == "collection_member")
    assert tombstone["id"] == str(uuid5(UUID(key), book))
    assert tombstone["deleted"]
    assert tombstone["data"] == {"collection_id": key, "book_id": book}
    assert push(client, user, member("add"))[0]["status"] == "applied"
    assert (
        push(client, user, operation("collection", "delete", id=key))[0]["status"]
        == "applied"
    )
    assert push(client, user, first)[0]["status"] == "gone"
    assert (
        push(
            client,
            user,
            operation("collection", "upsert", id=key, fields={"name": "Revive"}),
        )[0]["status"]
        == "gone"
    )
    snapshot = client.get("/v1/sync/changes", headers=user.headers).json()
    deleted = [
        c
        for c in snapshot["changes"]
        if c["type"].startswith("collection") and c["deleted"]
    ]
    assert len(deleted) == 2
    assert deleted[0]["type"] == "collection_member"
    assert deleted[1]["data"] == {}
    teammate = client.get("/v1/sync/changes", headers=library_users[1].headers).json()
    assert not any(c["type"].startswith("collection") for c in teammate["changes"])
    with Session(db_engine) as session:
        assert session.scalar(select(SyncState.head_rev)) == deleted[-1]["rev"]


@pytest.mark.parametrize("name", ["", " " * 5, "x" * 101, "bad\x00name", "bad\nname"])
def test_invalid_names(client, library_users, name):
    response = create(client, library_users[0], name)
    assert response.status_code == 422


def test_atomic_validation(client, library_users, epub_factory):
    user = library_users[0]
    book = upload(client, user, epub_factory, "A")
    key = create(client, user).json()["id"]
    response = ops(
        client,
        user,
        key,
        [
            {"op": "add", "book_id": book},
            {"op": "move", "book_id": str(uuid4()), "at": "start"},
        ],
    )
    assert response.status_code == 404
    assert (
        client.get(f"/v1/collections/{key}", headers=user.headers).json()["members"]
        == []
    )
    assert create(client, user, "TO READ").json()["code"] == "collection_name_taken"
    assert create(client, user, "duplicate", book_ids=[book, book]).status_code == 422
    assert create(client, user, "unknown", typo=True).json()["code"] == "unknown_field"
    assert (
        ops(
            client, user, key, [{"op": "add", "book_id": book, "position": "V"}]
        ).json()["code"]
        == "unknown_field"
    )
    response = client.post(
        "/v1/collections", headers=user.headers, content=b" " * (256 * 1024 + 1)
    )
    assert response.status_code == 413


@pytest.mark.parametrize("kind", ["device", "api", "agent"])
def test_every_route_token_kind_and_scopes(client, library_users, db_engine, kind):
    from booksync.auth.tokens import mint_token

    user = library_users[0]
    with Session(db_engine) as session:
        secret, _ = mint_token(
            session, user_id=user.user_id, device_id=user.device_id, kind=kind
        )
        readonly, _ = mint_token(
            session,
            user_id=user.user_id,
            device_id=user.device_id,
            kind=kind,
            scopes=["read"],
        )
        writeonly, _ = mint_token(
            session,
            user_id=user.user_id,
            device_id=user.device_id,
            kind=kind,
            scopes=["write"],
        )
        session.commit()
    headers = {"Authorization": f"Bearer {secret}"}
    path = "/v1/collections"
    key = client.post(path, headers=headers, json={"name": kind}).json()["id"]
    routes = [
        ("GET", path, None),
        ("POST", path, {"name": "other"}),
        ("GET", f"{path}/{key}", None),
        ("PATCH", f"{path}/{key}", {"name": "renamed"}),
        (
            "POST",
            f"{path}/{key}/members/ops",
            {"op_id": str(uuid4()), "ops": [{"op": "remove", "book_id": str(uuid4())}]},
        ),
        ("PUT", f"{path}/{key}/members", {"base_members_rev": 0, "book_ids": []}),
        ("DELETE", f"{path}/{key}", None),
    ]
    for method, route, body in routes:
        denied_secret = writeonly if method == "GET" else readonly
        denied = client.request(
            method,
            route,
            headers={"Authorization": f"Bearer {denied_secret}"},
            json=body,
        )
        assert denied.status_code == 403
        allowed = client.request(method, route, headers=headers, json=body)
        assert allowed.status_code == (
            200
            if "/ops" in route
            else {"GET": 200, "POST": 201, "PATCH": 200, "PUT": 200, "DELETE": 204}[
                method
            ]
        ), allowed.text
    assert "collections" in client.get("/v1/server").json()["features"]


def test_name_normalization_pagination_create_retry(client, library_users):
    user = library_users[0]
    key = str(uuid4())
    first = create(client, user, " Cafe\u0301 ", id=key)
    assert first.status_code == 201
    assert first.json()["name"] == "Café"
    assert (
        create(client, user, "Café", id=key, book_ids=[str(uuid4())]).status_code == 200
    )
    assert create(client, user, "Changed", id=key).status_code == 409
    assert create(client, user, "CAFÉ").json()["code"] == "collection_name_taken"
    lookup = client.get(
        "/v1/collections", headers=user.headers, params={"name": " CAFE\u0301 "}
    )
    assert [c["id"] for c in lookup.json()["collections"]] == [key]
    create(client, user, "Alpha")
    create(client, user, "Zulu")
    first_page = client.get("/v1/collections?limit=1", headers=user.headers).json()
    assert first_page["collections"][0]["name"] == "Alpha"
    token = first_page["next_page_token"]
    second_page = client.get(
        "/v1/collections",
        headers=user.headers,
        params={"limit": 1, "page_token": token},
    ).json()
    assert second_page["collections"][0]["name"] == "Café"
    assert (
        client.get(
            "/v1/collections",
            headers=library_users[1].headers,
            params={"page_token": token},
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/v1/collections",
            headers=user.headers,
            params={"name": "Alpha", "page_token": token},
        ).status_code
        == 400
    )
    path = f"/v1/collections/{key}"
    changed = client.patch(
        path, headers={**user.headers, "If-Match": '"0"'}, json={"name": "Changed"}
    )
    assert changed.status_code == 409
    assert (
        client.patch(
            path, headers={**user.headers, "If-Match": '"0"'}, json={"name": "Café"}
        ).status_code
        == 200
    )
    assert (
        client.patch(path, headers=user.headers, json={"name": "Zulu"}).json()["code"]
        == "collection_name_taken"
    )
    assert client.delete(path, headers=user.headers).status_code == 204
    assert create(client, user, "Café", id=key).status_code == 410
    assert create(client, user, "Café").status_code == 201


def test_put_minimal_writes_and_member_validation(
    client, library_users, epub_factory, db_engine
):
    from booksync.library.collection_order import stable_members
    from booksync.models import CollectionMember

    user = library_users[0]
    books = [upload(client, user, epub_factory, title) for title in "ABCDEF"]
    row = create(client, user, book_ids=books).json()
    key = row["id"]
    desired = [books[i] for i in [5, 0, 1, 3, 2, 4]]
    with Session(db_engine) as session:
        before = {
            str(m.book_id): (m.rev, m.added_at)
            for m in session.scalars(select(CollectionMember))
        }
    result = client.put(
        f"/v1/collections/{key}/members",
        headers=user.headers,
        json={"base_members_rev": row["members_rev"], "book_ids": desired},
    )
    assert result.status_code == 200, result.text
    assert result.json()["book_ids"] == desired
    keep = stable_members(books, desired)
    with Session(db_engine) as session:
        for member in session.scalars(select(CollectionMember)):
            rev, added = before[str(member.book_id)]
            assert member.added_at == added
            assert (member.rev == rev) == (str(member.book_id) in keep)
    failures = [
        ({"op": "move", "book_id": books[0]}, 422),
        ({"op": "move", "book_id": books[0], "at": {"before": books[0]}}, 422),
        ({"op": "move", "book_id": books[0], "at": {"before": str(uuid4())}}, 404),
        ({"op": "add", "book_id": books[0], "at": "typo"}, 422),
    ]
    for item, status in failures:
        response = ops(client, user, key, [item])
        assert response.status_code == status
        assert response.json()["errors"][0]["path"].startswith("ops[0]")
    absent = upload(client, user, epub_factory, "Absent")
    assert (
        ops(
            client, user, key, [{"op": "move", "book_id": absent, "at": "start"}]
        ).json()["code"]
        == "not_a_member"
    )
    assert (
        ops(
            client,
            user,
            key,
            [{"op": "add", "book_id": books[0], "at": {"before": absent}}],
        ).json()["code"]
        == "not_a_member"
    )


def test_fractional_keys_and_local_repair(
    client, library_users, epub_factory, db_engine
):
    from booksync.library.collection_order import keys_between
    from booksync.models import CollectionMember
    from booksync.sync.collections import POSITION

    for left, right in [
        (None, None),
        (None, "1"),
        ("V", "V1"),
        ("V", None),
        ("0001", "00010001"),
    ]:
        keys = keys_between(left, right, 20)
        assert len(keys) == 20
        assert keys == sorted(set(keys))
        assert all(POSITION.fullmatch(key) for key in keys)
        assert left is None or left < keys[0]
        assert right is None or keys[-1] < right
    assert keys_between("V", "V", 1) is None
    assert keys_between(None, "0" * 127 + "1", 1) is None
    user = library_users[0]
    a, b, c = sorted(upload(client, user, epub_factory, title) for title in "ABC")
    key = create(client, user, book_ids=[a, b]).json()["id"]
    push(
        client,
        user,
        *[
            operation(
                "collection_member",
                "move",
                collection_id=key,
                book_id=book,
                fields={"position": "V"},
            )
            for book in [a, b]
        ],
    )
    with Session(db_engine) as session:
        prior = {
            str(m.book_id): m.rev for m in session.scalars(select(CollectionMember))
        }
    response = ops(client, user, key, [{"op": "add", "book_id": c, "at": {"after": a}}])
    assert response.json()["book_ids"] == [a, c, b]
    with Session(db_engine) as session:
        changed = [
            m
            for m in session.scalars(select(CollectionMember))
            if str(m.book_id) in prior and m.rev != prior[str(m.book_id)]
        ]
        assert len(changed) == 1


def test_collection_limit(client, library_users, db_engine):
    from datetime import UTC, datetime

    from sqlalchemy import insert

    from booksync.models import Collection
    from booksync.sync.collections import MAX_COLLECTIONS, MAX_MEMBERS

    assert (MAX_COLLECTIONS, MAX_MEMBERS) == (200, 5000)
    user = library_users[0]
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        session.execute(
            insert(Collection),
            [
                dict(
                    user_id=user.user_id,
                    id=uuid4(),
                    rev=i + 1,
                    name=f"Collection {i}",
                    name_key=f"collection {i}",
                    field_meta={},
                    members_rev=0,
                    updated_at=now,
                )
                for i in range(200)
            ],
        )
        session.get(SyncState, 1).head_rev = 200
        session.commit()
    assert create(client, user).json()["code"] == "collection_limit_reached"
    result = push(
        client,
        user,
        operation("collection", "upsert", id=str(uuid4()), fields={"name": "201"}),
    )[0]
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "collection_limit_reached"
    assert (
        len(
            client.get("/v1/collections?limit=500", headers=user.headers).json()[
                "collections"
            ]
        )
        == 200
    )


def test_member_limit_and_unpaginated_read(client, library_users, db_engine):
    from datetime import UTC, datetime

    from sqlalchemy import insert

    from booksync.models import Book, Collection, CollectionMember

    user = library_users[0]
    row = create(client, user).json()
    key = row["id"]
    ids = [uuid4() for _ in range(5001)]
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        session.execute(
            insert(Book),
            [
                dict(id=key, tenant_id=user.tenant_id, rev=i + 2, title=str(i))
                for i, key in enumerate(ids)
            ],
        )
        session.execute(
            insert(CollectionMember),
            [
                dict(
                    user_id=user.user_id,
                    collection_id=UUID(key),
                    book_id=book_id,
                    rev=i + 5003,
                    position="V",
                    added_at=now,
                    updated_at=now,
                )
                for i, book_id in enumerate(ids[:5000])
            ],
        )
        session.get(Collection, (user.user_id, UUID(key))).members_rev = 10002
        session.get(SyncState, 1).head_rev = 10002
        session.commit()
    response = client.get(f"/v1/collections/{key}", headers=user.headers)
    assert len(response.json()["members"]) == response.json()["member_count"] == 5000
    assert "next_page_token" not in response.json()
    response = ops(client, user, key, [{"op": "add", "book_id": str(ids[-1])}])
    assert response.status_code == 409
    assert response.json()["code"] == "collection_limit_reached"
    result = push(
        client,
        user,
        operation(
            "collection_member",
            "add",
            collection_id=key,
            book_id=str(ids[-1]),
            fields={"position": "W"},
        ),
    )[0]
    assert result["error"]["code"] == "collection_limit_reached"
    response = client.put(
        f"/v1/collections/{key}/members",
        headers=user.headers,
        json={"base_members_rev": 10002, "book_ids": [str(i) for i in ids]},
    )
    assert response.status_code == 409
    response = create(client, user, "too many", book_ids=[str(i) for i in ids])
    assert response.status_code == 409
    assert create(client, user, "still available").status_code == 201


@pytest.mark.parametrize(
    "route", ["create", "rename", "delete", "ops", "set", "push", "desired", "report"]
)
@pytest.mark.parametrize(
    "condition", ["token_revoked", "device_revoked", "expired", "disabled"]
)
def test_waiting_write_rechecks_auth(
    client, library_users, epub_factory, db_engine, monkeypatch, route, condition
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta
    from threading import Event

    from booksync.models import Device, Token, User
    from booksync.sync.revisions import lock_sync_state, locked_tenant_id

    user = library_users[0]
    book = upload(client, user, epub_factory, "A")
    row = create(client, user, book_ids=[book]).json()
    path = f"/v1/collections/{row['id']}"
    with Session(db_engine) as session:
        session.get(Token, user.token_id).last_used_at = datetime.now(UTC)
        device = session.get(Device, user.device_id)
        device.last_seen_at = datetime.now(UTC)
        device.library_management_supported = True
        state = session.get(SyncState, 1)
        epoch, before = state.epoch, state.head_rev
        session.commit()
    method, endpoint, body = {
        "create": ("POST", "/v1/collections", {"name": "blocked"}),
        "rename": ("PATCH", path, {"name": "blocked"}),
        "delete": ("DELETE", path, None),
        "ops": (
            "POST",
            path + "/members/ops",
            {"op_id": str(uuid4()), "ops": [{"op": "remove", "book_id": book}]},
        ),
        "set": (
            "PUT",
            path + "/members",
            {"base_members_rev": row["members_rev"], "book_ids": []},
        ),
        "push": (
            "POST",
            "/v1/sync/push",
            {
                "ops": [
                    operation(
                        "collection", "upsert", id=row["id"], fields={"name": "blocked"}
                    )
                ]
            },
        ),
        "desired": (
            "POST",
            f"/v1/devices/{user.device_id}/library/desired",
            {
                "epoch": epoch,
                "tenant_id": str(user.tenant_id),
                "items": [
                    {"op_id": str(uuid4()), "book_id": book, "desired_state": "pinned"}
                ],
            },
        ),
        "report": (
            "POST",
            f"/v1/devices/{user.device_id}/library/report",
            {"epoch": epoch, "tenant_id": str(user.tenant_id), "items": []},
        ),
    }[route]
    waiting = Event()

    def observed_lock(session, user_id):
        waiting.set()
        return locked_tenant_id(session, user_id)

    module = (
        "booksync.sync.push"
        if route == "push"
        else "booksync.library.device_library"
        if route in {"desired", "report"}
        else "booksync.library.collections"
    )
    monkeypatch.setattr(module + ".locked_tenant_id", observed_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(db_engine) as blocker:
            lock_sync_state(blocker)
            future = pool.submit(
                client.request, method, endpoint, headers=user.headers, json=body
            )
            assert waiting.wait(5), "Request did not reach the write lock"
            with Session(db_engine) as revoker:
                if condition == "token_revoked":
                    revoker.get(Token, user.token_id).revoked_at = datetime.now(UTC)
                elif condition == "device_revoked":
                    revoker.get(Device, user.device_id).revoked_at = datetime.now(UTC)
                elif condition == "expired":
                    revoker.get(Token, user.token_id).expires_at = datetime.now(
                        UTC
                    ) - timedelta(seconds=1)
                else:
                    revoker.get(User, user.user_id).disabled_at = datetime.now(UTC)
                revoker.commit()
            blocker.commit()
        response = future.result(timeout=5)
    assert response.status_code == 401, response.text
    assert (
        response.json()["code"]
        == {
            "token_revoked": "token_revoked",
            "device_revoked": "token_revoked",
            "expired": "token_expired",
            "disabled": "user_disabled",
        }[condition]
    )
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).head_rev == before
        assert session.get(Device, user.device_id).library_last_reported_at is None


def test_soft_removed_etag_purge_and_prune(
    client, library_users, epub_factory, db_engine
):
    from datetime import UTC, datetime, timedelta

    from booksync.models import Book, Collection, CollectionMember
    from booksync.sync.prune import prune

    user, other = library_users
    book = upload(client, user, epub_factory, "A")
    key = create(client, user, book_ids=[book]).json()["id"]
    other_key = create(client, other, book_ids=[book]).json()["id"]
    path = f"/v1/collections/{key}"
    early_cursor = client.get("/v1/sync/changes", headers=user.headers).json()["cursor"]
    first = client.get(path, headers=user.headers)
    assert (
        client.patch(
            f"/v1/books/{book}", headers=user.headers, json={"title": "Changed"}
        ).status_code
        == 200
    )
    title_changed = client.get(path, headers=user.headers)
    assert title_changed.headers["etag"] != first.headers["etag"]
    assert (
        client.patch(
            f"/v1/books/{book}",
            headers=user.headers,
            json={"authors": [{"name": "Author"}]},
        ).status_code
        == 200
    )
    authors_changed = client.get(path, headers=user.headers)
    assert authors_changed.headers["etag"] != title_changed.headers["etag"]
    assert client.delete(f"/v1/books/{book}", headers=user.headers).status_code == 204
    removed = client.get(path, headers=user.headers)
    assert removed.headers["etag"] != authors_changed.headers["etag"]
    assert removed.json()["members"][0]["removed"]
    assert removed.json()["member_count"] == 1
    assert (
        client.delete(f"/v1/books/{book}?purge=true", headers=user.headers).status_code
        == 204
    )
    for who, collection_id in [(user, key), (other, other_key)]:
        current = client.get(
            f"/v1/collections/{collection_id}", headers=who.headers
        ).json()
        assert current["member_count"] == 0
        changes = client.get("/v1/sync/changes", headers=who.headers).json()["changes"]
        assert any(c["type"] == "collection_member" and c["deleted"] for c in changes)
    client.delete(path, headers=user.headers)
    cursor = client.get("/v1/sync/changes", headers=user.headers).json()["cursor"]
    with Session(db_engine) as session:
        old = datetime.now(UTC) - timedelta(days=181)
        for model, column in [
            (Book, "purged_at"),
            (Collection, "deleted_at"),
            (CollectionMember, "deleted_at"),
        ]:
            for row in session.scalars(
                select(model).where(getattr(model, column).is_not(None))
            ):
                setattr(row, column, old)
        session.commit()
        counts = prune(session, client.app.state.settings)
        assert counts["collection_members"] == 2
        assert counts["collections"] == 1
        assert counts["books"] == 1
    expired = client.get(
        "/v1/sync/changes", headers=user.headers, params={"cursor": early_cursor}
    )
    assert expired.status_code == 410
    assert expired.json()["reason"] == "pruned"
    # The old cursor at the old head remains valid; a cursor preceding pruned
    # rows expires. Use the original snapshot's lower head for that case.
    assert (
        client.get(
            "/v1/sync/changes", headers=user.headers, params={"cursor": cursor}
        ).status_code
        == 200
    )


def test_team_leave_replay_and_epoch_rebuild(
    client, library_users, epub_factory, db_engine
):
    from booksync.models import Tenant
    from booksync.sync.prune import reset_epoch
    from booksync.tenants import remove_member

    user = library_users[0]
    a, b = [upload(client, user, epub_factory, title) for title in "AB"]
    key = create(client, user, book_ids=[a, b]).json()["id"]
    edit_id = str(uuid4())
    items = [{"op": "move", "book_id": a, "at": "end"}]
    original = ops(client, user, key, items, edit_id)
    assert original.status_code == 200
    snapshot = client.get("/v1/sync/changes", headers=user.headers).json()
    with Session(db_engine) as session:
        reset_epoch(session)
    stale = client.post(
        "/v1/sync/push",
        headers=user.headers,
        json={
            "epoch": snapshot["epoch"],
            "ops": [
                operation(
                    "collection_member",
                    "add",
                    collection_id=key,
                    book_id=a,
                    fields={"position": "Z"},
                )
            ],
        },
    )
    assert stale.status_code == 410
    assert stale.json()["reason"] == "epoch_changed"
    rebuilt = client.get("/v1/sync/changes", headers=user.headers).json()
    assert len([c for c in rebuilt["changes"] if c["type"] == "collection_member"]) == 2
    ops(client, user, key, [{"op": "remove", "book_id": a}])
    # A pending move remains move on recovery. It cannot revive a tombstone.
    moved = push(
        client,
        user,
        operation(
            "collection_member",
            "move",
            collection_id=key,
            book_id=a,
            fields={"position": "Z"},
        ),
        epoch=rebuilt["epoch"],
    )[0]
    assert moved["status"] == "gone"
    with Session(db_engine) as session:
        remove_member(session, session.get(Tenant, user.tenant_id), user.user_id)
        session.commit()
    current = client.get(f"/v1/collections/{key}", headers=user.headers)
    assert current.status_code == 200
    assert current.json()["members"] == []
    replay = ops(client, user, key, items, edit_id)
    assert replay.status_code == 410
    assert "entity" not in replay.json()
    changes = client.get("/v1/sync/changes", headers=user.headers).json()["changes"]
    assert (
        len([c for c in changes if c["type"] == "collection_member" and c["deleted"]])
        == 2
    )


def test_migration_upgrade_downgrade_upgrade(db_engine, library_users, client):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from test_migrations import ALEMBIC_INI

    from booksync.models import Collection

    key = UUID(create(client, library_users[0]).json()["id"])
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    command.downgrade(config, "0012_device_library")
    try:
        with db_engine.connect() as connection:
            assert not {"collections", "collection_members"}.intersection(
                inspect(connection).get_table_names()
            )
    finally:
        command.upgrade(config, "head")
    with Session(db_engine) as session:
        assert session.get(Collection, (library_users[0].user_id, key)) is None
    assert create(client, library_users[0]).status_code == 201


def test_sync_validation_paged_feed_and_replay(
    client, library_users, epub_factory, db_engine
):
    user = library_users[0]
    book = upload(client, user, epub_factory, "A")
    first, second = [
        create(client, user, name).json()["id"] for name in ["First", "Second"]
    ]
    entries = [
        operation(
            "collection_member",
            "add",
            collection_id=key,
            book_id=book,
            fields={"position": "V"},
        )
        for key in [first, second]
    ]
    assert all(r["status"] == "applied" for r in push(client, user, *entries))
    op = {**entries[0], "fields": {"position": "W"}}
    assert push(client, user, op)[0]["error"]["code"] == "op_id_reused"
    for fields, code in [
        ({"position": "V0"}, "validation_failed"),
        ({"position": "x" * 129}, "validation_failed"),
        ({"position": "not a key"}, "validation_failed"),
        ({}, "validation_failed"),
        ({"position": "V", "typo": True}, "unknown_field"),
    ]:
        result = push(
            client,
            user,
            operation(
                "collection_member",
                "move",
                collection_id=first,
                book_id=book,
                fields=fields,
            ),
        )[0]
        assert result["status"] == "rejected"
        assert result["error"]["code"] == code
    missing = operation(
        "collection_member",
        "add",
        collection_id=first,
        book={"sha256": "f" * 64},
        fields={"position": "V"},
    )
    assert push(client, user, missing)[0]["status"] == "retry"
    missing["collection_id"] = str(uuid4())
    assert push(client, user, missing)[0]["status"] == "gone"
    # Two memberships for one book must remain distinct across cursor pages.
    changes, cursor = [], None
    while True:
        params = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        page = client.get(
            "/v1/sync/changes", headers=user.headers, params=params
        ).json()
        changes.extend(page["changes"])
        cursor = page["cursor"]
        if not page["has_more"]:
            break
    assert {c["id"] for c in changes if c["type"] == "collection_member"} == {
        str(uuid5(UUID(k), book)) for k in [first, second]
    }
    # A later rename can put a collection after its member in the snapshot.
    assert (
        client.patch(
            f"/v1/collections/{first}", headers=user.headers, json={"name": "Renamed"}
        ).status_code
        == 200
    )
    page = client.get("/v1/sync/changes", headers=user.headers).json()
    kinds = [(c["type"], c["id"]) for c in page["changes"]]
    assert kinds.index(
        ("collection_member", str(uuid5(UUID(first), book)))
    ) < kinds.index(("collection", first))


def test_batch_limit_and_failed_op_id_can_retry(client, library_users, epub_factory):
    user = library_users[0]
    a, b = [upload(client, user, epub_factory, title) for title in "AB"]
    key = create(client, user, book_ids=[a]).json()["id"]
    failed_id = str(uuid4())
    items = [
        {"op": "add", "book_id": b},
        {"op": "move", "book_id": a, "at": {"before": str(uuid4())}},
    ]
    assert ops(client, user, key, items, failed_id).status_code == 404
    # The failed atomic request did not reserve its op_id.
    assert (
        ops(client, user, key, [{"op": "add", "book_id": b}], failed_id).status_code
        == 200
    )
    assert (
        ops(client, user, key, [{"op": "add", "book_id": b}] * 501).status_code == 422
    )
    assert ops(client, user, key, []).status_code == 422


def test_collection_snapshot_consistency(
    client, library_users, epub_factory, db_engine, monkeypatch
):
    import booksync.library.collections as service

    user = library_users[0]
    a, b = [upload(client, user, epub_factory, title) for title in "AB"]
    row = create(client, user, book_ids=[a]).json()
    original = service.summary

    def concurrent_edit(session, collection):
        result = original(session, collection)
        # Another transaction commits between the summary and member reads.
        assert (
            ops(client, user, row["id"], [{"op": "add", "book_id": b}]).status_code
            == 200
        )
        return result

    # Invoke the competing HTTP write once, without recursively wrapping the
    # write response's summary call.
    def interleave(session, collection):
        monkeypatch.setattr(service, "summary", original)
        return concurrent_edit(session, collection)

    monkeypatch.setattr(service, "summary", interleave)
    response = client.get(f"/v1/collections/{row['id']}", headers=user.headers)
    assert response.json()["members_rev"] == row["members_rev"]
    assert [m["book_id"] for m in response.json()["members"]] == [a]
    assert (
        client.get(f"/v1/collections/{row['id']}", headers=user.headers).json()[
            "member_count"
        ]
        == 2
    )


def test_write_does_not_invert_device_revocation_locks(
    client, library_users, db_engine
):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime

    from booksync.models import Device

    user = library_users[0]
    # Warm auth bookkeeping so the next request does not touch last_seen_at.
    assert create(client, user).status_code == 201
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(db_engine) as revoker:
            # revoke_device flushes its device update before updating tokens.
            # A writer may share-lock its token, but must not then wait on the
            # device row while the revoker waits to update that same token.
            revoker.get(Device, user.device_id).revoked_at = datetime.now(UTC)
            revoker.flush()
            pending = pool.submit(create, client, user, "Before revoke commits")
            try:
                response = pending.result(timeout=2)
            finally:
                revoker.rollback()
        assert response.status_code == 201


@pytest.mark.parametrize("purged_target", [False, True])
def test_rest_replay_survives_purged_book(
    client, library_users, epub_factory, purged_target
):
    user = library_users[0]
    a, b = [upload(client, user, epub_factory, title) for title in "AB"]
    key = create(client, user, book_ids=[a, b]).json()["id"]
    edit_id = str(uuid4())
    items = [{"op": "move", "book_id": a, "at": "end"}]
    original = ops(client, user, key, items, edit_id)
    assert original.status_code == 200
    purged = a if purged_target else b
    assert (
        client.delete(
            f"/v1/books/{purged}?purge=true", headers=user.headers
        ).status_code
        == 204
    )
    replay = ops(client, user, key, items, edit_id)
    assert replay.status_code == 200, replay.text
    assert replay.json() == {**original.json(), "replayed": True}
    members = client.get(f"/v1/collections/{key}", headers=user.headers).json()[
        "members"
    ]
    assert [m["book_id"] for m in members] == [b if purged_target else a]


def test_remove_unknown_and_purged_books_is_noop(
    client, library_users, epub_factory, db_engine
):
    user = library_users[0]
    a, b = [upload(client, user, epub_factory, title) for title in "AB"]
    key = create(client, user, book_ids=[a]).json()["id"]
    assert (
        client.delete(f"/v1/books/{a}?purge=true", headers=user.headers).status_code
        == 204
    )
    with Session(db_engine) as session:
        before = session.get(SyncState, 1).head_rev
    for book in [str(uuid4()), a]:
        response = ops(client, user, key, [{"op": "remove", "book_id": book}])
        assert response.status_code == 200, response.text
        assert response.json()["results"][0]["changed"] is False
        result = push(
            client,
            user,
            operation("collection_member", "remove", collection_id=key, book_id=book),
        )[0]
        assert result["status"] == "applied"
        assert (result["rev"] == 0) == (book != a)
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).head_rev == before
    response = ops(
        client,
        user,
        key,
        [{"op": "remove", "book_id": str(uuid4())}, {"op": "add", "book_id": b}],
    )
    assert response.status_code == 200
    assert response.json()["book_ids"] == [b]
