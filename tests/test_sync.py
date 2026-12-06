import copy
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.auth.tokens import mint_token
from booksync.models import (
    AppliedOp,
    Device,
    DevicePosition,
    Position,
    SyncState,
    Tenant,
    Token,
    User,
)
from booksync.sync.cursors import decode_cursor, encode_cursor
from booksync.sync.pull import pull_changes
from booksync.sync.push import payload_hash, push_ops


@pytest.fixture
def readers(db_engine):
    people = []
    with Session(db_engine) as session:
        # One shared tenant: the existing suites exercise a household library.
        tenant = Tenant(name="household", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        for index in range(2):
            user = User(
                username=f"reader-{index}", password_hash="unused", tenant_id=tenant.id
            )
            session.add(user)
            session.flush()
            for device_number in range(2):
                device = Device(
                    user_id=user.id,
                    name=f"Device {index}-{device_number}",
                    platform="ios",
                )
                session.add(device)
                session.flush()
                secret, token = mint_token(
                    session, user_id=user.id, device_id=device.id
                )
                session.flush()
                people.append(
                    SimpleNamespace(
                        headers={"Authorization": f"Bearer {secret}"},
                        user_id=user.id,
                        device_id=device.id,
                        token_id=token.id,
                        tenant_id=tenant.id,
                    )
                )
        session.commit()
    return people


def upload(client, reader, epub_factory, title="Sync book"):
    response = client.post(
        "/v1/books",
        headers=reader.headers,
        files={
            "file": ("book.epub", epub_factory(title), "application/epub+zip"),
        },
    )
    assert response.status_code == 201
    return response.json()["book"]


def operation(target, *, base=0, progress=0.2, **overrides):
    return {
        "op_id": str(uuid4()),
        "type": "position",
        "action": "set",
        "book_id": target["id"],
        "base_rev": base,
        "fields": {
            "locator": {
                "href": "OEBPS/chapter.xhtml",
                "locations": {"totalProgression": progress},
            },
            "file_sha256": target["file"]["sha256"],
            "client_time": "2026-12-05T01:02:03Z",
        },
        **overrides,
    }


def push(client, reader, *ops, epoch=None):
    body = {"ops": list(ops)}
    if epoch is not None:
        body["epoch"] = epoch
    return client.post("/v1/sync/push", headers=reader.headers, json=body)


def pull(client, reader, **params):
    response = client.get("/v1/sync/changes", headers=reader.headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_position_two_devices_and_noop(client, db_engine, readers, epub_factory):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    epoch = pull(client, phone)["epoch"]
    first = operation(book)
    response = push(client, phone, first)
    assert response.status_code == 200, response.text
    assert response.json()["results"] == [
        {"op_id": first["op_id"], "status": "applied", "rev": 2}
    ]
    sequential = operation(book, base=2, progress=0.3)
    assert push(client, tablet, sequential, epoch=epoch).json()["head_rev"] == 3
    conflict = push(client, phone, operation(book, progress=0.9)).json()["results"][0]
    assert conflict["status"] == "conflict" and conflict["rev"] == 3
    assert conflict["entity"]["data"]["device_id"] == str(tablet.device_id)
    path = f"/v1/books/{book['id']}"
    positions = client.get(path + "/positions", headers=phone.headers).json()
    assert positions["position"]["locator"] == sequential["fields"]["locator"]
    assert len(positions["device_positions"]) == 2
    assert {
        row["locator"]["locations"]["totalProgression"]
        for row in positions["device_positions"]
    } == {0.3, 0.9}
    assert (
        client.get(path, headers=phone.headers).json()["position"]
        == positions["position"]
    )
    # Same device's queued ops never conflict even with the same stale baseline.
    batch = [operation(book, progress=value) for value in (0.4, 0.5)]
    result = push(client, tablet, *batch).json()
    assert [row["status"] for row in result["results"]] == ["applied", "applied"]
    assert [row["rev"] for row in result["results"]] == [4, 5]
    noop = operation(book, progress=0.5)
    assert push(client, tablet, noop).json()["head_rev"] == 5
    with Session(db_engine) as session:
        assert (
            session.get(Position, (phone.user_id, UUID(book["id"]))).total_progression
            == 0.5
        )
        assert session.scalar(select(func.count()).select_from(DevicePosition)) == 2


def test_idempotency_payload_reuse_retry_and_gone(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = operation(book)
    first = push(client, reader, op).json()
    # Sorting object keys and whitespace do not affect identity; op_id is excluded.
    reordered = dict(reversed(list(op.items())))
    replay = push(client, reader, reordered).json()
    assert replay["results"][0] == {**first["results"][0], "replayed": True}
    changed = copy.deepcopy(op)
    changed["fields"]["locator"]["href"] = "other.xhtml"
    rejected = push(client, reader, changed).json()["results"][0]
    assert (
        rejected["status"] == "rejected" and rejected["error"]["code"] == "op_id_reused"
    )
    missing = operation(book, book_id=str(uuid4()))
    gone = push(client, reader, missing).json()["results"][0]
    assert gone["status"] == "gone"
    assert push(client, reader, missing).json()["results"][0] == {
        **gone,
        "replayed": True,
    }
    unknown = operation(book, type="future_entity")
    bad = push(client, reader, unknown).json()["results"][0]
    assert bad["status"] == "rejected"
    data = epub_factory("Upload later")
    retry = operation(
        book, book_id=None, book={"sha256": hashlib.sha256(data).hexdigest()}
    )
    retry["fields"]["file_sha256"] = retry["book"]["sha256"]
    result = push(client, reader, retry).json()["results"][0]
    assert result["status"] == "retry" and result["error"]["code"] == "book_not_found"
    with Session(db_engine) as session:
        assert session.get(AppliedOp, (reader.user_id, UUID(retry["op_id"]))) is None
        stored = session.get(AppliedOp, (reader.user_id, UUID(op["op_id"])))
        assert stored.payload_hash == payload_hash(op)
        assert session.get(AppliedOp, (reader.user_id, UUID(unknown["op_id"]))) is None
    response = client.post(
        "/v1/books",
        headers=reader.headers,
        files={"file": ("book.epub", data, "application/epub+zip")},
    )
    assert response.status_code == 201
    assert push(client, reader, retry).json()["results"][0]["status"] == "applied"


def test_bad_op_savepoints_and_removed_book(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    client.delete(f"/v1/books/{book['id']}", headers=reader.headers)
    invalid = operation(book)
    invalid["fields"]["locator"]["href"] = "/absolute"
    good = operation(book)
    response = push(
        client,
        reader,
        invalid,
        good,
        {"op_id": str(uuid4())},
        operation(book, progress=0.8),
    )
    assert response.status_code == 200
    rows = response.json()["results"]
    assert [row["status"] for row in rows] == [
        "rejected",
        "applied",
        "rejected",
        "applied",
    ]
    assert rows[0]["error"]["code"] == "invalid_locator"
    with Session(db_engine) as session:
        assert session.get(AppliedOp, (reader.user_id, UUID(invalid["op_id"]))) is None
        assert session.get(SyncState, 1).head_rev == 4


@pytest.mark.parametrize("scenario", ["epoch", "future", "missing"])
def test_epoch_checks_apply_nothing(client, db_engine, readers, epub_factory, scenario):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    epoch = pull(client, reader)["epoch"]
    ops = [operation(book), operation(book, base=2 if scenario == "future" else 1)]
    response = push(
        client,
        reader,
        *ops,
        epoch="old"
        if scenario == "epoch"
        else None
        if scenario == "missing"
        else epoch,
    )
    assert response.status_code == (400 if scenario == "missing" else 410)
    if scenario != "missing":
        assert response.json()["reason"] == "epoch_changed"
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).head_rev == 1
        for model in (Position, DevicePosition, AppliedOp):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_shared_books_private_positions_and_final_cursor(
    client, db_engine, readers, epub_factory
):
    first, _, second, _ = readers
    books = [upload(client, first, epub_factory, f"Book {index}") for index in range(6)]
    for book in books:
        assert push(client, first, operation(book)).status_code == 200
    last = push(client, second, operation(books[0], progress=0.8)).json()["head_rev"]
    result = pull(client, first, limit=3)
    seen = result["changes"]
    assert decode_cursor(result["cursor"]).kind == "s"
    while result["has_more"]:
        result = pull(client, first, cursor=result["cursor"], limit=3)
        seen.extend(result["changes"])
    assert [row["rev"] for row in seen] == list(range(1, last))
    assert decode_cursor(result["cursor"]).rev == last
    assert decode_cursor(result["cursor"]).kind == "i"
    assert result["head_rev"] == last
    other = pull(client, second)
    assert len([row for row in other["changes"] if row["type"] == "book"]) == 6
    positions = [row for row in other["changes"] if row["type"] == "position"]
    assert len(positions) == 1 and positions[0]["data"]["device_id"] == str(
        second.device_id
    )
    with Session(db_engine) as session:
        assert session.get(Device, first.device_id).last_pull_rev == 0
    empty = pull(client, first, cursor=result["cursor"])
    assert empty["changes"] == []
    with Session(db_engine) as session:
        assert session.get(Device, first.device_id).last_pull_rev == last
    pull(
        client,
        first,
        cursor=encode_cursor("i", result["epoch"], first.tenant_id, 0),
        limit=1,
    )
    with Session(db_engine) as session:
        assert session.get(Device, first.device_id).last_pull_rev == last
    path = f"/v1/books/{books[0]['id']}/positions"
    assert len(client.get(path, headers=second.headers).json()["device_positions"]) == 1


def test_snapshot_paging_skips_minimum_and_cursor_reasons(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    for index in range(4):
        upload(client, reader, epub_factory, f"Book {index}")
    page = pull(client, reader, limit=1)
    with Session(db_engine) as session:
        session.get(SyncState, 1).min_valid_rev = 4
        session.commit()
    seen = list(page["changes"])
    while page["has_more"]:
        page = pull(client, reader, cursor=page["cursor"], limit=1)
        seen.extend(page["changes"])
    assert len(seen) == 4
    assert decode_cursor(page["cursor"]).rev == 4
    for mode, epoch, rev, reason in [
        ("i", page["epoch"], 1, "pruned"),
        ("i", page["epoch"], 5, "epoch_changed"),
        ("s", page["epoch"], 5, "epoch_changed"),
        ("i", "old", 1, "epoch_changed"),
    ]:
        response = client.get(
            "/v1/sync/changes",
            headers=reader.headers,
            params={"cursor": encode_cursor(mode, epoch, reader.tenant_id, rev)},
        )
        assert response.status_code == 410 and response.json()["reason"] == reason
    assert (
        client.get(
            "/v1/sync/changes?cursor=invalid", headers=reader.headers
        ).status_code
        == 400
    )


def test_recent_paging_and_user_scope(client, readers, epub_factory):
    first, _, other, _ = readers
    books = [upload(client, first, epub_factory, f"Book {index}") for index in range(4)]
    for book in books[:2]:
        push(client, first, operation(book))
    push(client, other, operation(books[2]))
    seen, params = [], {"sort": "recent", "limit": 1}
    while True:
        response = client.get("/v1/books", headers=first.headers, params=params)
        assert response.status_code == 200, response.text
        data = response.json()
        seen += [row["id"] for row in data["items"]]
        if data["next_page_token"] is None:
            break
        params["page_token"] = data["next_page_token"]
    assert seen[:2] == [books[1]["id"], books[0]["id"]]
    assert len(set(seen)) == 4
    result = client.get("/v1/books?sort=recent", headers=other.headers).json()
    assert result["items"][0]["id"] == books[2]["id"]
    assert (
        client.get(f"/v1/books/{books[0]['id']}", headers=other.headers).json()[
            "position"
        ]
        is None
    )
    assert (
        client.get(f"/v1/books/{uuid4()}/positions", headers=first.headers).status_code
        == 404
    )


def test_push_pull_limits_protocol_and_scopes(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    for path, method in [
        ("/v1/sync/changes", client.get),
        ("/v1/sync/push", client.post),
    ]:
        response = method(
            path, headers={**reader.headers, "Booksync-Client": "reader/1 (sync 0)"}
        )
        assert (
            response.status_code == 426 and response.json()["code"] == "client_too_old"
        )
        assert method(path).status_code == 401
    for headers in [
        {},
        {"Booksync-Client": "reader/1 (sync 1)"},
        {"Booksync-Client": "reader/1"},
    ]:
        assert (
            client.get(
                "/v1/sync/changes", headers={**reader.headers, **headers}
            ).status_code
            == 200
        )
    assert push(client, reader, *([operation(book)] * 501)).status_code == 413
    assert (
        client.post(
            "/v1/sync/push", headers=reader.headers, content=b" " * (4 * 1024**2 + 1)
        ).status_code
        == 413
    )
    assert (
        client.post("/v1/sync/push", headers=reader.headers, content="{").status_code
        == 400
    )
    assert (
        client.get("/v1/sync/changes?limit=1001", headers=reader.headers).status_code
        == 422
    )
    assert (
        client.get("/v1/sync/changes?limit=0", headers=reader.headers).status_code
        == 422
    )
    with Session(db_engine) as session:
        session.get(Token, reader.token_id).scopes = ["read"]
        session.commit()
    assert push(client, reader, operation(book)).status_code == 403


def test_concurrent_pushes_and_pull_never_skip_commits(
    client, db_engine, readers, epub_factory
):
    first, _, second, _ = readers
    books = [
        upload(client, first, epub_factory, f"Book {index}") for index in range(12)
    ]
    initial = pull_changes(db_engine, first.user_id, first.device_id, None, 500)
    epoch = initial["epoch"]
    barrier = Barrier(3)

    def writer(reader, chosen):
        barrier.wait(timeout=5)
        revs = []
        for book in chosen:
            with Session(db_engine) as session:
                result = push_ops(
                    session, reader.user_id, reader.device_id, epoch, [operation(book)]
                )
                revs.append(result["head_rev"])
        return revs

    seen, cursor = [], initial["cursor"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer, reader, books) for reader in (first, second)]
        barrier.wait(timeout=5)
        while not all(future.done() for future in futures):
            page = pull_changes(db_engine, first.user_id, first.device_id, cursor, 2)
            seen.extend(page["changes"])
            cursor = page["cursor"]
        committed = [future.result(timeout=10) for future in futures]
    while True:
        page = pull_changes(db_engine, first.user_id, first.device_id, cursor, 2)
        seen.extend(page["changes"])
        cursor = page["cursor"]
        if not page["has_more"]:
            break
    assert [row["rev"] for row in seen] == committed[0]
    assert len(seen) == 12
    assert sorted(committed[0] + committed[1]) == list(range(13, 37))
    assert decode_cursor(cursor).rev == 36


def test_pull_is_one_readonly_repeatable_read_snapshot(
    client, db_engine, readers, epub_factory, monkeypatch
):
    import booksync.sync.pull as module

    reader = readers[0]
    book = upload(client, reader, epub_factory)
    original = module.feed_branches

    def inspect_transaction(user_id, tenant_id):
        # Commit after pull has read head_rev but before it loads feed rows.
        with Session(db_engine) as session:
            push_ops(session, reader.user_id, reader.device_id, None, [operation(book)])
        return original(user_id, tenant_id)

    from sqlalchemy import event

    characteristics = []

    def before_execute(connection, cursor, statement, parameters, context, executemany):
        if "UNION ALL" in statement:
            characteristics.append(
                connection.exec_driver_sql("SHOW transaction_isolation").scalar()
            )
            characteristics.append(
                connection.exec_driver_sql("SHOW transaction_read_only").scalar()
            )

    monkeypatch.setattr(module, "feed_branches", inspect_transaction)
    event.listen(db_engine, "before_cursor_execute", before_execute)
    try:
        page = pull_changes(db_engine, reader.user_id, reader.device_id, None, 500)
    finally:
        event.remove(db_engine, "before_cursor_execute", before_execute)
    assert page["head_rev"] == 1
    assert [row["rev"] for row in page["changes"]] == [1]
    assert characteristics == ["repeatable read", "on"]


def test_database_rejection_rolls_back_only_its_savepoint(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    invalid = operation(book)
    # JSON permits NUL, but Postgres JSONB cannot represent it. A single
    # unrepresentable report must not roll back valid siblings in the batch.
    invalid["fields"]["locator"]["extra"] = "\x00"
    response = push(
        client, reader, operation(book), invalid, operation(book, progress=0.7)
    )
    assert response.status_code == 200
    results = response.json()["results"]
    assert [row["status"] for row in results] == ["applied", "rejected", "applied"]
    assert response.json()["head_rev"] == 3
    with Session(db_engine) as session:
        assert session.get(AppliedOp, (reader.user_id, UUID(invalid["op_id"]))) is None
        report = session.get(
            DevicePosition, (reader.user_id, UUID(book["id"]), reader.device_id)
        )
        assert report.locator["locations"]["totalProgression"] == 0.7


def test_concurrent_replays_take_lock_before_idempotency_check(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = operation(book)
    barrier = Barrier(2)

    def send():
        with Session(db_engine) as session:
            barrier.wait(timeout=5)
            return push_ops(session, reader.user_id, reader.device_id, None, [op])

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        results = [future.result(timeout=10) for future in futures]
    assert [result["head_rev"] for result in results] == [2, 2]
    assert sorted(
        result["results"][0].get("replayed", False) for result in results
    ) == [False, True]
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(AppliedOp)) == 1


def test_incremental_paging_and_tombstone_data(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    initial = pull(client, reader)
    assert decode_cursor(initial["cursor"]).rev == 0
    books = [
        upload(client, reader, epub_factory, f"Book {index}") for index in range(3)
    ]
    for book in books:
        push(client, reader, operation(book))
    with Session(db_engine) as session:
        from booksync.sync.revisions import allocate_rev, lock_sync_state

        lock_sync_state(session)
        row = session.get(Position, (reader.user_id, UUID(books[0]["id"])))
        row.rev = allocate_rev(session)
        row.deleted_at = datetime.now(UTC)
        row.locator = row.total_progression = row.device_id = row.file_sha256 = (
            row.client_time
        ) = None
        session.commit()
    page = pull(client, reader, cursor=initial["cursor"], limit=2)
    seen = list(page["changes"])
    while page["has_more"]:
        assert decode_cursor(page["cursor"]).kind == "i"
        page = pull(client, reader, cursor=page["cursor"], limit=2)
        seen.extend(page["changes"])
    assert [row["rev"] for row in seen] == [1, 2, 3, 5, 6, 7]
    assert seen[-1]["deleted"] is True
    assert seen[-1]["data"] == {"book_id": books[0]["id"]}
    assert "id" not in seen[0]["data"] and "rev" not in seen[0]["data"]


def test_default_pull_limit_respects_configured_max(client, readers, epub_factory):
    reader = readers[0]
    for index in range(3):
        upload(client, reader, epub_factory, f"Limit {index}")
    client.app.state.settings.pull_max_limit = 2
    page = pull(client, reader)
    assert len(page["changes"]) == 2 and page["has_more"]
    assert (
        client.get("/v1/sync/changes?limit=3", headers=reader.headers).status_code
        == 422
    )


def test_pull_releases_auth_connection_before_opening_snapshot(
    client, readers, monkeypatch
):
    import booksync.api.sync as module

    original = module.pull_changes
    checked_out = []

    def inspect_connections(engine, *args):
        checked_out.append(engine.pool.checkedout())
        return original(engine, *args)

    monkeypatch.setattr(module, "pull_changes", inspect_connections)
    # The second request exercises auth's throttled path, which leaves its
    # read transaction open unless the endpoint explicitly ends it.
    pull(client, readers[0])
    pull(client, readers[0])
    assert checked_out == [0, 0]


@pytest.mark.parametrize(
    "op_id",
    [
        "AABBCCDD-1234-4567-890A-BBCCDDEEFF00",
        "invalid",
        12,
        {"bad": "id"},
        None,
    ],
)
def test_rejected_op_echoes_normalized_uuid_or_original_value(client, readers, op_id):
    # Missing required fields prevent the Operation model from being built,
    # even when its op_id itself is a valid uppercase UUID.
    result = push(client, readers[0], {"op_id": op_id, "base_rev": 0}).json()[
        "results"
    ][0]
    expected = (
        str(UUID(op_id))
        if isinstance(op_id, str) and op_id.startswith("AABB")
        else op_id
    )
    assert result["status"] == "rejected" and result["op_id"] == expected


def test_position_page_query_count_is_constant(
    client, db_engine, readers, epub_factory
):
    from sqlalchemy import event

    reader = readers[0]
    books = [
        upload(client, reader, epub_factory, f"Batch {index}") for index in range(6)
    ]
    baseline = pull(client, reader)
    for index, book in enumerate(books):
        push(client, readers[index % 2], operation(book))
    statements = []

    def count_queries(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    counts = []
    event.listen(db_engine, "before_cursor_execute", count_queries)
    try:
        for limit in (1, 6):
            statements.clear()
            page = pull_changes(
                db_engine, reader.user_id, reader.device_id, baseline["cursor"], limit
            )
            counts.append(len(statements))
            assert len(page["changes"]) == limit
            assert all(
                change["data"]["device_name"].startswith("Device 0-")
                for change in page["changes"]
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", count_queries)
    assert counts[0] == counts[1]
    assert counts[1] <= 5


def test_first_push_without_epoch_applies_zero_base_ops(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    books = [
        upload(client, reader, epub_factory, f"First {index}") for index in range(2)
    ]
    ops = [operation(book) for book in books]
    # No preceding pull, and epoch is deliberately absent from the envelope.
    response = client.post("/v1/sync/push", headers=reader.headers, json={"ops": ops})
    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {"op_id": op["op_id"], "status": "applied", "rev": index + 3}
            for index, op in enumerate(ops)
        ],
        "head_rev": 4,
    }
    with Session(db_engine) as session:
        assert session.get(Device, reader.device_id).last_pull_rev == 0
        assert session.scalar(select(func.count()).select_from(Position)) == 2
