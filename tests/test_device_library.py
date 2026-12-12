"""Agent credentials and the tenant-scoped device library contract."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.orm import Session

from booksync.auth.tokens import mint_token
from booksync.models import AppliedOp, Device, SyncState, Token
from booksync.models import DeviceLibraryActivity as Activity
from booksync.models import DeviceLibraryIntent as Intent
from booksync.models import DeviceLibraryReport as Report


def context(db_engine, user):
    with Session(db_engine) as session:
        return {
            "epoch": session.get(SyncState, 1).epoch,
            "tenant_id": str(user.tenant_id),
        }


def endpoint(user, suffix=""):
    return f"/v1/devices/{user.device_id}/library{suffix}"


def register(client, db_engine, user):
    return client.post(
        endpoint(user, "/report"),
        headers=user.headers,
        json={**context(db_engine, user), "items": []},
    )


def intent(book_id, **kwargs):
    return {
        "op_id": str(uuid4()),
        "book_id": str(book_id),
        "desired_state": "pinned",
        **kwargs,
    }


def test_agent_creation_and_credential_gate(client, library_users):
    user = library_users[0]
    response = client.post(
        "/v1/tokens", headers=user.headers, json={"kind": "agent", "name": "Librarian"}
    )
    assert response.status_code == 201
    data = response.json()
    assert data["kind"] == "agent"
    assert data["scopes"] == ["read", "write"]
    assert response.headers["cache-control"] == "no-store"
    headers = {"Authorization": f"Bearer {data['token']}"}
    assert client.get("/v1/tokens", headers=headers).status_code == 403
    assert (
        client.post("/v1/tokens", headers=headers, json={"name": "escape"}).status_code
        == 403
    )
    assert client.delete(f"/v1/tokens/{data['id']}", headers=headers).status_code == 403
    assert client.get("/v1/devices", headers=headers).status_code == 200
    assert client.post("/v1/auth/logout", headers=headers).status_code == 204
    assert client.get("/v1/me", headers=headers).status_code == 401


def test_register_intent_replay_and_inventory(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    upload = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("test.epub", epub_factory(), "application/epub+zip")},
    )
    assert upload.status_code == 201
    book = upload.json()["book"]
    assert register(client, db_engine, user).status_code == 200
    payload = {**context(db_engine, user), "items": [intent(book["id"])]}
    response = client.post(
        endpoint(user, "/desired"), headers=user.headers, json=payload
    )
    assert response.status_code == 200
    result = response.json()["results"][0]
    assert result["status"] == "applied"
    assert result["desired"]["actor"] == "user"
    replay = client.post(
        endpoint(user, "/desired"), headers=user.headers, json=payload
    ).json()
    assert replay["results"][0] == {**result, "replayed": True}
    inventory = client.get(endpoint(user), headers=user.headers).json()
    assert inventory["items"][0]["on_device"] is None
    assert inventory["items"][0]["desired"] == result["desired"]
    assert (
        len(
            client.get(endpoint(user, "/activity"), headers=user.headers).json()[
                "events"
            ]
        )
        == 1
    )


def test_clearing_absent_intent_is_a_replayable_noop(
    client, db_engine, library_users, book
):
    user = library_users[0]
    register(client, db_engine, user)
    item = intent(book["id"], desired_state=None, base_rev=0)
    before = client.get(endpoint(user), headers=user.headers).json()["head_rev"]
    response = post_items(client, db_engine, user, [item]).json()
    result = response["results"][0]
    assert result["status"] == "applied"
    assert result["desired"]["rev"] == 0
    assert response["head_rev"] == before
    assert post_items(client, db_engine, user, [item]).json()["results"][0] == {
        **result,
        "replayed": True,
    }
    with Session(db_engine) as session:
        for model in (Intent, Activity):
            assert session.scalar(select(func.count()).select_from(model)) == 0


@pytest.fixture
def book(client, library_users, epub_factory):
    response = client.post(
        "/v1/books",
        headers=library_users[0].headers,
        files={"file": ("test.epub", epub_factory(), "application/epub+zip")},
    )
    assert response.status_code == 201
    return response.json()["book"]


def credential(
    db_engine, user, kind="agent", *, scopes=None, platform="agent", same_device=False
):
    with Session(db_engine) as session:
        device = (
            session.get(Device, user.device_id)
            if same_device
            else Device(user_id=user.user_id, name="Credential", platform=platform)
        )
        session.add(device)
        session.flush()
        secret, token = mint_token(
            session, user_id=user.user_id, device_id=device.id, kind=kind, scopes=scopes
        )
        session.flush()
        result = SimpleNamespace(
            headers={"Authorization": f"Bearer {secret}"},
            token_id=token.id,
            device_id=device.id,
            user_id=user.user_id,
            tenant_id=user.tenant_id,
            secret=secret,
        )
        session.commit()
        return result


def post_items(
    client, db_engine, user, items, suffix="/desired", *, headers=None, **outer
):
    return client.post(
        endpoint(user, suffix),
        headers=headers or user.headers,
        json={**context(db_engine, user), "items": items, **outer},
    )


def observation(book, **kwargs):
    return {
        "op_id": str(uuid4()),
        "book_id": book["id"],
        "observation_seq": 1,
        "present": True,
        "file_sha256": book["file"]["sha256"],
        "desired_rev": 0,
        "outcome": "observed",
        "reason": None,
        **kwargs,
    }


ROUTES = [
    ("GET", ""),
    ("GET", "/desired"),
    ("GET", "/activity"),
    ("POST", "/desired"),
    ("POST", "/report"),
]


@pytest.mark.parametrize("kind", ["device", "agent", "api"])
@pytest.mark.parametrize("method,suffix", ROUTES)
def test_route_kind_permissions(
    client, db_engine, library_users, book, kind, method, suffix
):
    user = library_users[0]
    assert register(client, db_engine, user).status_code == 200
    caller = credential(db_engine, user, kind, same_device=True)
    response = client.request(
        method,
        endpoint(user, suffix),
        headers=caller.headers,
        json={
            **context(db_engine, user),
            "items": [observation(book) if suffix == "/report" else intent(book["id"])],
        },
    )
    expected = (
        403
        if method == "POST"
        and (
            suffix == "/report"
            and kind != "device"
            or suffix == "/desired"
            and kind == "api"
        )
        else 200
    )
    assert response.status_code == expected, response.text
    if method == "POST" and expected == 200:
        assert response.json()["results"][0]["status"] == "applied"
        if suffix == "/desired":
            assert response.json()["results"][0]["desired"]["actor"] == (
                "agent" if kind == "agent" else "user"
            )


@pytest.mark.parametrize("kind", ["device", "agent", "api"])
@pytest.mark.parametrize("method,suffix", ROUTES)
def test_cross_owner_and_revoked_caller(
    client, db_engine, library_users, kind, method, suffix
):
    user, teammate = library_users
    caller = credential(db_engine, user, kind, same_device=True)
    payload = {**context(db_engine, user), "items": [intent(uuid4())]}
    response = client.request(
        method, endpoint(teammate, suffix), headers=caller.headers, json=payload
    )
    assert response.status_code == 404
    with Session(db_engine) as session:
        session.get(Token, caller.token_id).revoked_at = datetime.now(UTC)
        session.commit()
    assert (
        client.request(
            method, endpoint(user, suffix), headers=caller.headers, json=payload
        ).status_code
        == 401
    )


@pytest.mark.parametrize("method,suffix", ROUTES)
def test_scope_checks(client, db_engine, library_users, method, suffix):
    user = library_users[0]
    caller = credential(
        db_engine, user, "device", scopes=["write"] if method == "GET" else ["read"]
    )
    assert (
        client.request(
            method,
            endpoint(user, suffix),
            headers=caller.headers,
            json={**context(db_engine, user), "items": []},
        ).status_code
        == 403
    )


def test_report_self_binding_and_platforms(client, db_engine, library_users):
    user = library_users[0]
    for platform in ("ios", "android", "other", "web", "agent"):
        caller = credential(db_engine, user, "device", platform=platform)
        assert register(client, db_engine, caller).status_code == (
            200 if platform in ("ios", "android", "other") else 403
        )
        response = post_items(
            client, db_engine, user, [], "/report", headers=caller.headers
        )
        assert response.status_code == 403


def test_unsupported_and_revoked_target(client, db_engine, library_users, book):
    user = library_users[0]
    caller = credential(db_engine, user)
    assert (
        post_items(
            client, db_engine, user, [intent(book["id"])], headers=caller.headers
        ).json()["code"]
        == "device_library_unsupported"
    )
    assert register(client, db_engine, user).status_code == 200
    assert (
        client.delete(
            f"/v1/devices/{user.device_id}", headers=caller.headers
        ).status_code
        == 403
    )
    with Session(db_engine) as session:
        session.get(Device, user.device_id).revoked_at = datetime.now(UTC)
        session.commit()
    assert client.get(endpoint(user), headers=caller.headers).status_code == 200
    assert (
        post_items(
            client, db_engine, user, [intent(book["id"])], headers=caller.headers
        ).status_code
        == 410
    )


def test_unchanged_report_only_updates_observation(
    client, db_engine, library_users, book
):
    user = library_users[0]
    first = observation(book)
    response = post_items(client, db_engine, user, [first], "/report")
    result = response.json()["results"][0]
    assert result["status"] == "applied"
    with Session(db_engine) as session:
        generation = session.get(Device, user.device_id).library_report_generation
        head = session.get(SyncState, 1).head_rev
    replay = post_items(client, db_engine, user, [first], "/report").json()["results"][
        0
    ]
    assert replay == {**result, "replayed": True}
    unchanged = observation(book, observation_seq=2)
    second = post_items(client, db_engine, user, [unchanged], "/report").json()[
        "results"
    ][0]
    assert second["observation_seq"] == 2
    assert second["reported_at"] > result["reported_at"]
    with Session(db_engine) as session:
        assert (
            session.get(Device, user.device_id).library_report_generation == generation
        )
        assert session.get(SyncState, 1).head_rev == head
        assert session.scalar(select(func.count()).select_from(Activity)) == 1
    conflict = post_items(
        client, db_engine, user, [observation(book)], "/report"
    ).json()["results"][0]
    assert conflict["status"] == "conflict"
    assert conflict["observation_seq"] == 2
    changed = observation(
        book, observation_seq=3, outcome="failed", reason="storage_full"
    )
    assert (
        post_items(client, db_engine, user, [changed], "/report").json()["results"][0][
            "status"
        ]
        == "applied"
    )
    with Session(db_engine) as session:
        assert (
            session.get(Device, user.device_id).library_report_generation
            == generation + 1
        )
        assert session.scalar(select(func.count()).select_from(Activity)) == 2


@pytest.mark.parametrize(
    "fields,code",
    [
        ({"present": False}, "validation_failed"),
        ({"file_sha256": "0" * 64}, "checksum_mismatch"),
        ({"observation_seq": True}, "validation_failed"),
        ({"observation_seq": 0}, "validation_failed"),
        ({"desired_rev": None}, "validation_failed"),
        ({"outcome": "evicted"}, "validation_failed"),
        ({"reason": "private error text"}, "validation_failed"),
        ({"outcome": "failed", "reason": None}, "validation_failed"),
        ({"actor": "user"}, "unknown_field"),
    ],
)
def test_report_validation(client, db_engine, library_users, book, fields, code):
    result = post_items(
        client, db_engine, library_users[0], [observation(book, **fields)], "/report"
    ).json()["results"][0]
    assert result["status"] == "rejected"
    assert result["error"]["code"] == code


def test_intent_order_preconditions_noops_clears_and_reuse(
    client, db_engine, library_users, book
):
    user = library_users[0]
    register(client, db_engine, user)
    original = intent(book["id"], base_rev=0)
    first = post_items(client, db_engine, user, [original]).json()["results"][0]
    rev = first["desired"]["rev"]
    same = post_items(client, db_engine, user, [intent(book["id"])]).json()["results"][
        0
    ]
    assert same["desired"]["rev"] == rev
    stale = post_items(
        client,
        db_engine,
        user,
        [intent(book["id"], base_rev=0, desired_state="evicted")],
    ).json()["results"][0]
    assert stale["status"] == "conflict"
    assert stale["desired"]["rev"] == rev
    clear = post_items(
        client, db_engine, user, [intent(book["id"], desired_state=None, base_rev=rev)]
    ).json()["results"][0]
    assert clear["desired"]["state"] is None
    assert clear["desired"]["rev"] > rev
    assert post_items(client, db_engine, user, [original]).json()["results"][0] == {
        **first,
        "replayed": True,
    }
    reused = post_items(
        client, db_engine, user, [{**original, "desired_state": "evicted"}]
    ).json()["results"][0]
    assert reused["error"]["code"] == "op_id_reused"
    delta = client.get(
        endpoint(user, "/desired"), headers=user.headers, params={"since_rev": rev}
    ).json()
    assert delta["items"][0]["desired"] == clear["desired"]
    assert (
        client.get(
            endpoint(user, "/desired"),
            headers=user.headers,
            params={"since_rev": delta["head_rev"]},
        ).json()["items"]
        == []
    )
    # Changing credential provenance is a real intent even when the state matches.
    agent = credential(db_engine, user)
    changed = post_items(
        client,
        db_engine,
        user,
        [intent(book["id"], desired_state=None)],
        headers=agent.headers,
    ).json()["results"][0]
    assert changed["desired"]["actor"] == "agent"
    assert changed["desired"]["rev"] > clear["desired"]["rev"]


@pytest.mark.parametrize("report", [False, True])
def test_batch_envelope_and_item_failures(
    client, db_engine, library_users, book, report
):
    user = library_users[0]
    register(client, db_engine, user)
    suffix = "/report" if report else "/desired"
    valid = observation(book) if report else intent(book["id"])
    for items, outer, status, code in [
        ([valid, valid], {}, 422, "validation_failed"),
        ([valid] * 101, {}, 422, "validation_failed"),
        ([valid], {"actor": "agent"}, 422, "unknown_field"),
        ([valid], {"epoch": 123}, 422, "validation_failed"),
        ([valid], {"tenant_id": None}, 422, "validation_failed"),
    ]:
        response = post_items(client, db_engine, user, items, suffix, **outer)
        assert response.status_code == status
        assert response.json()["code"] == code
    bad = {**valid, "op_id": str(uuid4()), "book_id": str(uuid4()), "actor": "agent"}
    response = post_items(client, db_engine, user, [bad, valid], suffix).json()[
        "results"
    ]
    assert [item["status"] for item in response] == ["rejected", "applied"]
    assert response[0]["error"]["code"] == "unknown_field"
    # Item errors are not remembered, so fixing a rejected item can apply it.
    bad.pop("actor")
    assert (
        post_items(client, db_engine, user, [bad], suffix).json()["results"][0][
            "status"
        ]
        == "gone"
    )
    assert (
        client.post(
            endpoint(user, suffix), headers=user.headers, content="{"
        ).status_code
        == 400
    )
    assert (
        client.post(
            endpoint(user, suffix),
            headers=user.headers,
            content=b" " * (256 * 1024 + 1),
        ).status_code
        == 413
    )
    assert post_items(client, db_engine, user, [], suffix).status_code == (
        200 if report else 422
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("base_rev", None),
        ("base_rev", True),
        ("base_rev", -1),
        ("base_rev", 2**63),
        ("desired_state", "delete"),
        ("op_id", "bad"),
    ],
)
def test_intent_item_validation(client, db_engine, library_users, book, field, value):
    user = library_users[0]
    register(client, db_engine, user)
    response = post_items(
        client, db_engine, user, [intent(book["id"], **{field: value})]
    )
    assert response.status_code == 200
    assert response.json()["results"][0]["status"] == "rejected"


@pytest.mark.parametrize(
    "suffix,field", [("/desired", "base_rev"), ("/report", "desired_rev")]
)
@pytest.mark.parametrize(
    "mismatch,reason",
    [
        ("epoch", "epoch_changed"),
        ("tenant", "tenant_changed"),
        ("both", "tenant_and_epoch_changed"),
        ("head", "epoch_changed"),
    ],
)
def test_whole_batch_context_guards(
    client, db_engine, library_users, book, suffix, field, mismatch, reason
):
    user = library_users[0]
    register(client, db_engine, user)
    item = intent(book["id"]) if suffix == "/desired" else observation(book)
    outer = {}
    if mismatch in ("epoch", "both"):
        outer["epoch"] = "old"
    if mismatch in ("tenant", "both"):
        outer["tenant_id"] = str(uuid4())
    if mismatch == "head":
        item[field] = 2**63 - 1
    response = post_items(client, db_engine, user, [item], suffix, **outer)
    assert response.status_code == 410
    assert response.json()["reason"] == reason
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Intent)) == 0
        assert session.scalar(select(func.count()).select_from(Report)) == 0


@pytest.fixture
def three_books(client, library_users, epub_factory):
    books = []
    for number in range(3):
        result = client.post(
            "/v1/books",
            headers=library_users[0].headers,
            files={
                "file": (
                    "test.epub",
                    epub_factory(f"Book {number}"),
                    "application/epub+zip",
                )
            },
        )
        books.append(result.json()["book"])
    return books


@pytest.mark.parametrize("suffix", ["", "/desired", "/activity"])
def test_pagination_order_binding_and_restart(
    client, db_engine, library_users, three_books, suffix
):
    from booksync.api.pagination import decode_page_token, encode_page_token

    user = library_users[0]
    register(client, db_engine, user)
    post_items(client, db_engine, user, [intent(book["id"]) for book in three_books])
    first = client.get(
        endpoint(user, suffix), headers=user.headers, params={"limit": 1}
    ).json()
    token = first["next_page_token"]
    key = "events" if suffix == "/activity" else "items"
    assert token
    all_items = first[key]
    while token:
        page = client.get(
            endpoint(user, suffix),
            headers=user.headers,
            params={"limit": 1, "page_token": token},
        )
        assert page.status_code == 200, page.text
        all_items += page.json()[key]
        token = page.json()["next_page_token"]
    assert len(all_items) == 3
    if suffix == "/activity":
        assert [event["seq"] for event in all_items] == [3, 2, 1]
    else:
        assert [item["book_id"] for item in all_items] == sorted(
            book["id"] for book in three_books
        )
    token = first["next_page_token"]
    other_route = "" if suffix else "/desired"
    assert (
        client.get(
            endpoint(user, other_route),
            headers=user.headers,
            params={"page_token": token},
        ).status_code
        == 400
    )
    another = credential(db_engine, user, "device", platform="ios")
    assert (
        client.get(
            endpoint(another, suffix),
            headers=user.headers,
            params={"page_token": token},
        ).status_code
        == 400
    )
    for malformed in (
        "!",
        "e30",
        encode_page_token({**decode_page_token(token), "last": {}}),
    ):
        assert (
            client.get(
                endpoint(user, suffix),
                headers=user.headers,
                params={"page_token": malformed},
            ).status_code
            == 400
        )
    for field, value, reason in [
        ("tenant", str(uuid4()), "tenant_changed"),
        ("epoch", "old", "epoch_changed"),
    ]:
        tampered = encode_page_token({**decode_page_token(token), field: value})
        response = client.get(
            endpoint(user, suffix),
            headers=user.headers,
            params={"page_token": tampered},
        )
        assert response.status_code == 410
        assert response.json()["reason"] == reason
    post_items(
        client, db_engine, user, [intent(three_books[0]["id"], desired_state="evicted")]
    )
    response = client.get(
        endpoint(user, suffix), headers=user.headers, params={"page_token": token}
    )
    assert response.status_code == (200 if suffix == "/activity" else 409)
    if suffix == "/activity":
        assert all(event["seq"] <= 3 for event in response.json()["events"])
    else:
        assert response.json()["reason"] == "library_changed"


def test_report_generation_and_delta_page_binding(
    client, db_engine, library_users, three_books
):
    user = library_users[0]
    post_items(
        client, db_engine, user, [observation(book) for book in three_books], "/report"
    )
    post_items(client, db_engine, user, [intent(book["id"]) for book in three_books])
    first = client.get(
        endpoint(user, "/desired"),
        headers=user.headers,
        params={"limit": 1, "since_rev": 0},
    ).json()
    token = first["next_page_token"]
    assert (
        client.get(
            endpoint(user, "/desired"),
            headers=user.headers,
            params={"page_token": token},
        ).status_code
        == 400
    )
    params = {"page_token": token, "since_rev": 0}
    post_items(
        client,
        db_engine,
        user,
        [observation(three_books[0], observation_seq=2)],
        "/report",
    )
    assert (
        client.get(
            endpoint(user, "/desired"), headers=user.headers, params=params
        ).status_code
        == 200
    )
    post_items(
        client,
        db_engine,
        user,
        [
            observation(
                three_books[0], observation_seq=3, outcome="failed", reason="io_error"
            )
        ],
        "/report",
    )
    assert (
        client.get(
            endpoint(user, "/desired"), headers=user.headers, params=params
        ).status_code
        == 409
    )
    assert (
        client.get(
            endpoint(user, "/desired"), headers=user.headers, params={"since_rev": -1}
        ).status_code
        == 422
    )
    assert (
        client.get(
            endpoint(user, "/desired"),
            headers=user.headers,
            params={"since_rev": 2**63 - 1},
        ).status_code
        == 410
    )
    assert (
        client.get(
            endpoint(user), headers=user.headers, params={"limit": 501}
        ).status_code
        == 422
    )


def test_foreign_tenant_books_and_replay_after_purge(
    client, db_engine, library_users, book, epub_factory
):
    from booksync.models import Tenant, User

    user = library_users[0]
    with Session(db_engine) as session:
        tenant = Tenant(name="outside")
        session.add(tenant)
        session.flush()
        outsider = User(
            username="outsider", password_hash="unused", tenant_id=tenant.id
        )
        session.add(outsider)
        session.flush()
        other_user = SimpleNamespace(user_id=outsider.id, tenant_id=tenant.id)
        session.commit()
    other = credential(db_engine, other_user, "device", platform="ios")
    foreign_book = client.post(
        "/v1/books",
        headers=other.headers,
        files={
            "file": ("foreign.epub", epub_factory("Foreign"), "application/epub+zip")
        },
    ).json()["book"]
    register(client, db_engine, user)
    assert client.get(endpoint(other), headers=user.headers).status_code == 404
    for suffix, item in [
        ("/desired", intent(foreign_book["id"])),
        ("/report", observation(foreign_book)),
    ]:
        result = post_items(client, db_engine, user, [item], suffix).json()["results"][
            0
        ]
        assert result == {
            "op_id": item["op_id"],
            "book_id": item["book_id"],
            "status": "gone",
        }
    item = intent(book["id"])
    assert (
        post_items(client, db_engine, user, [item]).json()["results"][0]["status"]
        == "applied"
    )
    post_items(client, db_engine, user, [observation(book)], "/report")
    agent = credential(db_engine, user)
    assert (
        client.delete(
            f"/v1/books/{book['id']}?purge=true", headers=agent.headers
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"/v1/books/{book['id']}?purge=true", headers=user.headers
        ).status_code
        == 204
    )
    replay = post_items(client, db_engine, user, [item]).json()["results"][0]
    assert replay == {
        "op_id": item["op_id"],
        "book_id": item["book_id"],
        "status": "gone",
        "replayed": True,
    }
    assert (
        client.get(endpoint(user, "/activity"), headers=user.headers).json()["events"]
        == []
    )
    with Session(db_engine) as session:
        for model in (Intent, Report, Activity):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_membership_move_clears_capability_history_and_replay(
    client, db_engine, library_users, book
):
    from booksync.models import Tenant, User
    from booksync.tenants import add_member, remove_member

    user = library_users[0]
    register(client, db_engine, user)
    item = intent(book["id"])
    post_items(client, db_engine, user, [item])
    post_items(client, db_engine, user, [observation(book)], "/report")
    old_activity = client.get(
        endpoint(user, "/activity"), headers=user.headers, params={"limit": 1}
    ).json()
    assert old_activity["next_page_token"]
    old_seq = old_activity["events"][0]["seq"]
    old_context = context(db_engine, user)
    with Session(db_engine) as session:
        remove_member(session, session.get(Tenant, user.tenant_id), user.user_id)
        session.commit()
        new_tenant = session.get(User, user.user_id).tenant_id
        assert not session.get(Device, user.device_id).library_management_supported
        for model in (Intent, Report, Activity):
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.user_id == user.user_id)
                )
                == 0
            )
    response = client.post(
        endpoint(user, "/desired"),
        headers=user.headers,
        json={**old_context, "items": [item]},
    )
    assert response.status_code == 410
    assert response.json()["reason"] == "tenant_changed"
    assert client.get(endpoint(user), headers=user.headers).json()["items"] == []
    # Rejoining never restores old inventory or old-tenant replay payloads.
    user.tenant_id = new_tenant
    register(client, db_engine, user)
    with Session(db_engine) as session:
        add_member(
            session, session.get(Tenant, library_users[1].tenant_id), user.user_id
        )
        session.commit()
        assert not session.get(Device, user.device_id).library_management_supported
    user.tenant_id = library_users[1].tenant_id
    register(client, db_engine, user)
    assert (
        post_items(client, db_engine, user, [item]).json()["results"][0]["replayed"]
        is True
    )
    replay = post_items(client, db_engine, user, [item]).json()["results"][0]
    assert replay["status"] == "gone"
    assert "desired" not in replay
    # Rejoining cannot recover payloads or re-install discarded state.
    assert (
        client.get(endpoint(user, "/desired"), headers=user.headers).json()["items"]
        == []
    )
    post_items(client, db_engine, user, [intent(book["id"])])
    fresh = client.get(endpoint(user, "/activity"), headers=user.headers).json()
    assert fresh["events"][0]["seq"] > old_seq
    continued = client.get(
        endpoint(user, "/activity"),
        headers=user.headers,
        params={"page_token": old_activity["next_page_token"]},
    )
    assert continued.status_code == 200
    assert continued.json()["events"] == []


def test_activity_pruning_is_batched_and_scoped(db_engine, library_users, book):
    from booksync.library.device_library import prune_activity

    now = datetime.now(UTC)
    with Session(db_engine) as session:
        devices = [session.get(Device, user.device_id) for user in library_users]
        for user, device in zip(library_users, devices):
            device.library_activity_seq = 1002
            for seq in (1, 1001, 1002):
                session.add(
                    Activity(
                        user_id=user.user_id,
                        tenant_id=user.tenant_id,
                        device_id=device.id,
                        book_id=UUID(book["id"]),
                        seq=seq,
                        payload={"event": "device_report"},
                        created_at=now - timedelta(days=31) if seq == 1001 else now,
                    )
                )
        session.flush()
        prune_activity(session, now=now, device=devices[0])
        assert set(session.execute(select(Activity.device_id, Activity.seq))) == {
            (devices[0].id, 1002),
            (devices[1].id, 1),
            (devices[1].id, 1002),
        }
        statements = []

        def record(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db_engine, "before_cursor_execute", record)
        try:
            prune_activity(session, now=now)
        finally:
            event.remove(db_engine, "before_cursor_execute", record)
        assert len(statements) <= 2  # Independent of the number of devices.
        assert set(session.execute(select(Activity.device_id, Activity.seq))) == {
            (device.id, 1002) for device in devices
        }


def test_activity_pruning_and_idempotency_expiry(
    client, db_engine, library_users, book
):
    from booksync.library.device_library import prune_activity

    user = library_users[0]
    register(client, db_engine, user)
    item = intent(book["id"])
    post_items(client, db_engine, user, [item])
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        device = session.get(Device, user.device_id)
        for seq in range(2, 1004):
            session.add(
                Activity(
                    user_id=user.user_id,
                    tenant_id=user.tenant_id,
                    device_id=user.device_id,
                    book_id=UUID(book["id"]),
                    seq=seq,
                    payload={"event": "device_report"},
                    created_at=now,
                )
            )
        device.library_activity_seq = 1003
        session.flush()
        prune_activity(session, now=now, device=device)
        assert session.scalar(select(func.count()).select_from(Activity)) == 1000
        session.execute(
            update(Activity)
            .where(Activity.seq == 1003)
            .values(created_at=now - timedelta(days=31))
        )
        session.get(AppliedOp, (user.user_id, UUID(item["op_id"]))).created_at = (
            now - timedelta(days=31)
        )
        prune_activity(session, now=now)
        session.commit()
        assert session.scalar(select(func.count()).select_from(Activity)) == 999
        assert session.scalar(select(func.count()).select_from(Intent)) == 1
    replay = post_items(client, db_engine, user, [item]).json()["results"][0]
    assert "replayed" not in replay


@pytest.mark.parametrize(
    "budget,limit,agent,suffix,method",
    [
        ("agent:token", 120, True, None, "GET"),
        ("agent:user", 600, True, None, "GET"),
        ("mutation:token", 30, True, "/desired", "POST"),
        ("mutation:user", 120, True, "/desired", "POST"),
        ("library:token", 120, False, "", "GET"),
        ("library:user", 600, False, "/report", "POST"),
    ],
)
def test_all_fixed_window_budgets(
    client,
    db_engine,
    library_users,
    monkeypatch,
    book,
    budget,
    limit,
    agent,
    suffix,
    method,
):
    from booksync.models import RequestBudget

    user = library_users[0]
    caller = credential(db_engine, user) if agent else user
    register(client, db_engine, user)
    monkeypatch.setattr("booksync.auth.request_budgets.time.time", lambda: 12001)
    identity = caller.token_id if budget.endswith("token") else caller.user_id
    with Session(db_engine) as session:
        # Delete any real-clock counters before freezing this independent clock.
        session.query(RequestBudget).delete()
        session.add(
            RequestBudget(key=f"{budget}:{identity}", window=200, count=limit - 1)
        )
        session.commit()
    path = "/v1/me" if suffix is None else endpoint(user, suffix)
    payload = {
        **context(db_engine, user),
        "items": [intent(book["id"])] if suffix == "/desired" else [],
    }
    assert (
        client.request(method, path, headers=caller.headers, json=payload).status_code
        == 200
    )
    blocked = client.request(method, path, headers=caller.headers, content="malformed")
    assert blocked.status_code == 429
    assert blocked.headers["retry-after"] == "59"
    monkeypatch.setattr("booksync.auth.request_budgets.time.time", lambda: 12060)
    assert (
        client.request(method, path, headers=caller.headers, json=payload).status_code
        == 200
    )
    with Session(db_engine) as session:
        assert all(row.window == 201 for row in session.scalars(select(RequestBudget)))


@pytest.mark.parametrize(
    "data,code",
    [
        ({"name": ""}, "validation_failed"),
        ({"name": "x" * 256}, "validation_failed"),
        ({"scopes": ["read"]}, "validation_failed"),
        ({"kind": "administrator"}, "validation_failed"),
        ({"user_id": str(uuid4())}, "unknown_field"),
        ({"device_id": str(uuid4())}, "unknown_field"),
        ({"expires_at": "2000-01-01T00:00:00Z"}, "validation_failed"),
        ({"expires_at": "2099-01-01T00:00:00"}, "validation_failed"),
        ({"expires_at": 4070908800}, "validation_failed"),
    ],
)
def test_agent_token_validation(client, library_users, data, code):
    response = client.post(
        "/v1/tokens",
        headers=library_users[0].headers,
        json={"kind": "agent", "name": "Librarian", **data},
    )
    assert response.status_code == 422
    assert response.json()["code"] == code


def test_agent_revocation_audit_and_default_deny(
    client, db_engine, library_users, caplog
):
    from fastapi import Depends

    from booksync.auth.dependencies import current_principal

    user = library_users[0]
    data = client.post(
        "/v1/tokens",
        headers=user.headers,
        json={
            "kind": "agent",
            "name": "Librarian",
            "expires_at": "2099-01-01T00:00:00Z",
        },
    ).json()
    headers = {"Authorization": f"Bearer {data['token']}"}
    listed = client.get("/v1/tokens", headers=user.headers).json()
    row = next(row for row in listed if row["id"] == data["id"])
    assert row["kind"] == "agent" and row["last_used_at"] is None
    assert "token_hash" not in row and "token" not in row
    assert (
        client.patch(
            "/v1/me", headers=headers, json={"share_with_team": False}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/v1/devices/{user.device_id}", headers=headers, json={"name": "no"}
        ).status_code
        == 403
    )

    # Even a newly introduced route with a broad read/write dependency denies
    # agent credentials until it explicitly opts into the allowlist.
    @client.app.get("/v1/future")
    def future(principal=Depends(current_principal)):
        return {"unexpected": True}

    assert client.get("/v1/future", headers=headers).status_code == 403
    assert client.get("/v1/future", headers=user.headers).status_code == 200
    client.cookies.set("booksync_session", data["token"], path="/web")
    assert client.get("/web/books", follow_redirects=False).status_code == 303
    assert (
        client.delete(
            f"/v1/devices/{data['device_id']}", headers=user.headers
        ).status_code
        == 204
    )
    assert client.get("/v1/me", headers=headers).status_code == 401
    assert data["token"] not in caplog.text
    assert f"token={data['id']} kind=agent" in caplog.text
    assert "at=" in caplog.text


def test_shared_op_namespace_and_soft_removed_books(
    client, db_engine, library_users, book
):
    user = library_users[0]
    register(client, db_engine, user)
    op_id = str(uuid4())
    push = client.post(
        "/v1/sync/push",
        headers=user.headers,
        json={
            "epoch": context(db_engine, user)["epoch"],
            "ops": [
                {
                    "op_id": op_id,
                    "type": "book_state",
                    "base_rev": 0,
                    "action": "update",
                    "book_id": book["id"],
                    "fields": {"favorite": True},
                }
            ],
        },
    )
    assert push.json()["results"][0]["status"] == "applied"
    reused = post_items(
        client, db_engine, user, [intent(book["id"], op_id=op_id)]
    ).json()["results"][0]
    assert reused["error"]["code"] == "op_id_reused"
    item = intent(book["id"])
    post_items(client, db_engine, user, [item])
    report = observation(book, op_id=item["op_id"])
    assert (
        post_items(client, db_engine, user, [report], "/report").json()["results"][0][
            "error"
        ]["code"]
        == "op_id_reused"
    )
    assert (
        client.delete(f"/v1/books/{book['id']}", headers=user.headers).status_code
        == 204
    )
    assert (
        client.get(endpoint(user), headers=user.headers).json()["items"][0]["removed"]
        is True
    )
    assert (
        post_items(
            client, db_engine, user, [intent(book["id"], desired_state="evicted")]
        ).json()["results"][0]["status"]
        == "applied"
    )
    # Intents never restore or purge tenant content.
    assert (
        client.get(f"/v1/books/{book['id']}", headers=user.headers).json()["removed"]
        is True
    )


def test_agent_budget_precedes_json_decoding_on_existing_routes(
    client, db_engine, library_users, monkeypatch
):
    from booksync.models import RequestBudget

    user = library_users[0]
    agent = credential(db_engine, user)
    monkeypatch.setattr("booksync.auth.request_budgets.time.time", lambda: 12001)
    with Session(db_engine) as session:
        session.query(RequestBudget).delete()
        session.add(
            RequestBudget(key=f"agent:token:{agent.token_id}", window=200, count=120)
        )
        session.commit()
    response = client.patch(
        "/v1/me",
        headers={**agent.headers, "Content-Type": "application/json"},
        content="{",
    )
    assert response.status_code == 429


@pytest.mark.parametrize("method,suffix", ROUTES)
@pytest.mark.parametrize("condition", ["expired", "disabled", "device_revoked"])
def test_auth_lifecycle_on_every_route(
    client, db_engine, library_users, method, suffix, condition
):
    from booksync.models import User

    user = library_users[0]
    with Session(db_engine) as session:
        if condition == "expired":
            session.get(Token, user.token_id).expires_at = datetime.now(
                UTC
            ) - timedelta(seconds=1)
        elif condition == "disabled":
            session.get(User, user.user_id).disabled_at = datetime.now(UTC)
        else:
            session.get(Device, user.device_id).revoked_at = datetime.now(UTC)
        session.commit()
    response = client.request(
        method,
        endpoint(user, suffix),
        headers=user.headers,
        json={**context(db_engine, user), "items": []},
    )
    assert response.status_code == 401
    assert (
        response.json()["code"]
        == {
            "expired": "token_expired",
            "disabled": "user_disabled",
            "device_revoked": "token_revoked",
        }[condition]
    )


@pytest.mark.parametrize("report", [False, True])
def test_write_rechecks_revocation_after_lock_with_stale_auth(
    client, db_engine, library_users, book, monkeypatch, report
):
    from booksync.library import device_library

    user = library_users[0]
    register(client, db_engine, user)
    caller = user if report else credential(db_engine, user)
    lock = device_library.locked_tenant_id

    def revoke_before_lock(session, user_id):
        # Middleware has already authenticated. Commit the revoke before the
        # writer acquires sync_state, as if it waited behind the revoker.
        with Session(db_engine) as revoker:
            revoker.get(Token, caller.token_id).revoked_at = datetime.now(UTC)
            revoker.commit()
        return lock(session, user_id)

    monkeypatch.setattr(device_library, "locked_tenant_id", revoke_before_lock)
    response = post_items(
        client,
        db_engine,
        user,
        [observation(book) if report else intent(book["id"])],
        "/report" if report else "/desired",
        headers=caller.headers,
    )
    assert response.status_code == 401
    assert response.json()["code"] == "token_revoked"
    with Session(db_engine) as session:
        for model in (Intent, Report, Activity, AppliedOp):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_concurrent_identical_intents_commit_once(
    client, db_engine, library_users, book
):
    from concurrent.futures import ThreadPoolExecutor

    user = library_users[0]
    register(client, db_engine, user)
    payload = {**context(db_engine, user), "items": [intent(book["id"])]}

    def send(_):
        response = client.post(
            endpoint(user, "/desired"), headers=user.headers, json=payload
        )
        assert response.status_code == 200, response.text
        return response.json()["results"][0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(send, range(8)))
    assert sum(result.get("replayed", False) for result in results) == 7
    assert len({result["desired"]["rev"] for result in results}) == 1
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Activity)) == 1


def test_concurrent_budgets_are_shared_and_atomic(db_engine, library_users):
    from concurrent.futures import ThreadPoolExecutor

    from booksync.auth.request_budgets import enforce_budgets
    from booksync.errors import ApiError

    user = library_users[0]

    def reserve(_):
        try:
            enforce_budgets(
                db_engine,
                token_id=user.token_id,
                user_id=user.user_id,
                agent=True,
                library=True,
                mutation=True,
            )
            return True
        except ApiError as exc:
            assert exc.status == 429
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(40))) == 30


def test_report_racing_device_revocation_has_no_deadlock(
    client, db_engine, library_users, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic

    from sqlalchemy import text

    from booksync.auth.dependencies import recheck_write_auth
    from booksync.auth.management import revoke_device

    user = library_users[0]
    assert client.get("/v1/me", headers=user.headers).status_code == 200
    payload = {**context(db_engine, user), "items": []}
    checked_auth, revoker_ready, continue_report = Event(), Event(), Event()
    connections = {}

    def pause_report(session, principal):
        recheck_write_auth(session, principal)
        connections["writer"] = session.scalar(text("SELECT pg_backend_pid()"))
        checked_auth.set()
        assert continue_report.wait(5)

    def revoke():
        with Session(db_engine) as session:
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            connections["revoker"] = session.scalar(text("SELECT pg_backend_pid()"))
            revoker_ready.set()
            revoke_device(session, user.user_id, user.device_id)
            session.commit()

    monkeypatch.setattr("booksync.auth.dependencies.recheck_write_auth", pause_report)
    with ThreadPoolExecutor(max_workers=2) as pool:
        report = pool.submit(
            client.post, endpoint(user, "/report"), headers=user.headers, json=payload
        )
        try:
            assert checked_auth.wait(5)
            revocation = pool.submit(revoke)
            assert revoker_ready.wait(5)
            # Wait until the real revoker contends with the accepted report.
            # With the old order it holds the device and waits for the token;
            # with the fix it waits for the token before touching the device.
            with Session(db_engine) as observer:
                deadline = monotonic() + 5
                while True:
                    blockers = observer.scalar(
                        text("SELECT pg_blocking_pids(:pid)"),
                        {"pid": connections["revoker"]},
                    )
                    if connections["writer"] in blockers:
                        break
                    assert monotonic() < deadline, "Revoker did not wait for report"
                    Event().wait(0.01)
        finally:
            continue_report.set()
        response = report.result(timeout=5)
        revocation.result(timeout=5)
    assert response.status_code == 200, response.text
    with Session(db_engine) as session:
        assert session.get(Token, user.token_id).revoked_at is not None
        device = session.get(Device, user.device_id)
        assert device.revoked_at is not None
        assert device.library_last_reported_at is not None
    assert (
        client.post(
            endpoint(user, "/report"), headers=user.headers, json=payload
        ).status_code
        == 401
    )


def test_clearing_a_missing_intent_is_a_noop(client, db_engine, library_users, book):
    user = library_users[0]
    register(client, db_engine, user)
    with Session(db_engine) as session:
        before = session.scalar(select(func.count()).select_from(Activity))
    response = client.post(
        endpoint(user, "/desired"),
        headers=user.headers,
        json={
            **context(db_engine, user),
            "items": [intent(book["id"], desired_state=None)],
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["status"] == "applied"
    assert result["desired"]["rev"] == 0 and result["desired"]["state"] is None
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Activity)) == before


def test_budget_checks_of_different_users_do_not_block_each_other(
    client, db_engine, library_users
):
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import text

    from booksync.auth.request_budgets import enforce_budgets, user_lock_key

    first, second = library_users[0], library_users[1]
    kwargs = {"agent": True, "library": False, "mutation": False}
    with Session(db_engine) as holder:
        # Another user's budget check is stuck holding its lock.
        holder.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": user_lock_key(first.user_id)},
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                other = pool.submit(
                    enforce_budgets,
                    db_engine,
                    token_id=second.token_id,
                    user_id=second.user_id,
                    **kwargs,
                )
                other.result(timeout=10)  # would hang on one global lock
                same = pool.submit(
                    enforce_budgets,
                    db_engine,
                    token_id=first.token_id,
                    user_id=first.user_id,
                    **kwargs,
                )
                with pytest.raises(TimeoutError):
                    same.result(timeout=0.5)
                holder.rollback()
                same.result(timeout=10)
            finally:
                # Never leave the lock held: executor shutdown would wait forever.
                holder.rollback()
