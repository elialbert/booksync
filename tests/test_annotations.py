import copy
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_sync import pull, push, upload
from test_sync import readers as sync_readers

from booksync.models import Annotation, Book, BookState, SyncState

readers = sync_readers


def edit(book, fields, *, kind="annotation", action="upsert", id=None, base=0, **extra):
    return {
        "op_id": str(uuid4()),
        "type": kind,
        "action": action,
        "id": id or (str(uuid4()) if kind == "annotation" else book["id"]),
        "book_id": book["id"],
        "base_rev": base,
        "fields": fields,
        **extra,
    }


def highlight(book, **fields):
    return edit(
        book,
        {
            "kind": "highlight",
            "locator": {
                "href": "OEBPS/chapter.xhtml",
                "type": "application/xhtml+xml",
                "locations": {
                    "totalProgression": 0.2,
                    "partialCfi": "/4/2",
                    "extra": [1, 2],
                },
                "text": {"before": "a ", "highlight": "tiny story", "after": " ends"},
                "unknown": {"nested": [True, None, "é"]},
            },
            "file_sha256": book["file"]["sha256"].upper(),
            "color": "yellow",
            "style": "underline",
            "note": "original",
            "client_data": {
                "vreader": {"anchor": {"range": [1, 5]}, "extras": [None, "é"]}
            },
            "client_created_at": "2026-12-05T01:02:03Z",
            **fields,
        },
    )


def send(client, reader, op, epoch=None):
    response = push(client, reader, op, epoch=epoch)
    assert response.status_code == 200, response.text
    return response.json()["results"][0]


def test_stale_rest_remove_returns_current_row(client, readers, epub_factory):
    reader, _, other, _ = readers
    book = upload(client, reader, epub_factory)
    path = f"/v1/books/{book['id']}"
    assert (
        client.patch(
            path, headers=other.headers, json={"title": "Other edit"}
        ).status_code
        == 200
    )
    # Unrelated metadata changes do not conflict with removal, like PATCH.
    response = client.delete(path, headers={**reader.headers, "If-Match": '"1"'})
    assert response.status_code == 204
    removed = client.get(path, headers=reader.headers).json()
    # Removing an already-removed book is a no-op even with an old baseline.
    assert (
        client.delete(path, headers={**other.headers, "If-Match": '"0"'}).status_code
        == 204
    )
    assert client.get(path, headers=reader.headers).json() == removed
    restored = client.patch(path, headers=other.headers, json={"removed": False}).json()
    for method, kwargs in (
        (client.delete, {}),
        (client.patch, {"json": {"removed": True}}),
    ):
        response = method(path, headers={**reader.headers, "If-Match": '"1"'}, **kwargs)
        assert response.status_code == 409
        assert response.json()["code"] == "precondition_failed"
        assert response.json()["entity"] == restored
    assert client.get(path, headers=reader.headers).json()["removed"] is False


def test_lossless_highlight_roundtrip_provenance_and_privacy(
    client, db_engine, readers, epub_factory
):
    phone, tablet, other, _ = readers
    book = upload(client, phone, epub_factory)
    op = highlight(book)
    for key in ("op_id", "id", "book_id"):
        op[key] = op[key].upper()
    result = send(client, phone, op)
    assert result["status"] == "applied"
    assert result["id"] == op["id"].lower()
    assert result["book_id"] == book["id"]
    assert result["op_id"] == op["op_id"].lower()
    change = next(
        row for row in pull(client, tablet)["changes"] if row["type"] == "annotation"
    )
    assert change["data"]["locator"] == op["fields"]["locator"]
    assert change["data"]["client_data"] == op["fields"]["client_data"]
    assert change["data"]["file_sha256"] == book["file"]["sha256"]
    with Session(db_engine) as session:
        row = session.get(Annotation, (phone.user_id, UUID(op["id"])))
        assert row.total_progression == 0.2
        assert row.field_meta == {
            field: {"rev": result["rev"], "device": str(phone.device_id)}
            for field in op["fields"]
        }
    assert not any(
        row["type"] == "annotation" for row in pull(client, other)["changes"]
    )
    assert (
        client.get("/v1/annotations?q=STORY", headers=other.headers).json()["items"]
        == []
    )
    for method in (client.get, client.patch, client.delete):
        kwargs = {"json": {"color": "green"}} if method == client.patch else {}
        assert (
            method(
                f"/v1/annotations/{op['id']}", headers=other.headers, **kwargs
            ).status_code
            == 404
        )
    assert (
        len(
            client.get("/v1/annotations?q=STORY", headers=tablet.headers).json()[
                "items"
            ]
        )
        == 1
    )
    assert (
        len(
            client.get("/v1/annotations?q=ORIGINAL", headers=tablet.headers).json()[
                "items"
            ]
        )
        == 1
    )
    assert (
        client.get("/v1/annotations?q=%", headers=tablet.headers).json()["items"] == []
    )
    # A second UUID at the same locator is a distinct highlight.
    duplicate = copy.deepcopy(op)
    duplicate.update(id=str(uuid4()), op_id=str(uuid4()))
    assert send(client, phone, duplicate)["status"] == "applied"
    assert (
        len(
            client.get(
                f"/v1/books/{book['id']}/annotations", headers=phone.headers
            ).json()["items"]
        )
        == 2
    )


def test_annotation_concurrent_fields_merge_and_delete(
    client, db_engine, readers, epub_factory
):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    op = highlight(book, note=None)
    initial = send(client, phone, op)
    epoch = pull(client, phone)["epoch"]
    target = op["id"]
    changed_locator = {"href": "OEBPS/other.xhtml", "text": {"highlight": "new"}}
    first = send(
        client,
        phone,
        edit(
            book,
            {
                "color": "pink",
                "note": "phone note",
                "locator": changed_locator,
            },
            id=target,
            base=initial["rev"],
        ),
        epoch,
    )
    concurrent = edit(
        book,
        {
            "color": "green",
            "note": "tablet note",
            "style": "squiggle",
            "locator": op["fields"]["locator"],
        },
        id=target,
        base=initial["rev"],
    )
    second = send(client, tablet, concurrent, epoch)
    assert second["status"] == "conflict"
    assert {row["field"] for row in second["conflicts"]} == {"color", "locator"}
    assert second["rev"] > first["rev"]
    assert second["entity"]["data"]["note"] == "phone note\n\ntablet note"
    assert second["entity"]["data"]["style"] == "squiggle"
    assert second["entity"]["data"]["locator"] == changed_locator
    assert send(client, tablet, concurrent, epoch)["replayed"] is True
    # A stale same-device update applies; create-of-existing is an update.
    same_device = edit(book, {"style": "underline"}, id=target)
    assert send(client, tablet, same_device)["status"] == "applied"
    deleted = send(client, phone, edit(book, {}, id=target, action="delete"))
    assert deleted["status"] == "applied"
    assert (
        send(client, tablet, edit(book, {"note": "late"}, id=target))["status"]
        == "gone"
    )
    repeated = send(client, tablet, edit(book, {}, id=target, action="delete"))
    assert repeated["rev"] == deleted["rev"]
    tombstone = next(
        row for row in pull(client, phone)["changes"] if row["type"] == "annotation"
    )
    assert tombstone == {
        "type": "annotation",
        "id": target,
        "rev": deleted["rev"],
        "deleted": True,
        "data": {"book_id": book["id"]},
    }
    with Session(db_engine) as session:
        row = session.get(Annotation, (phone.user_id, UUID(target)))
        assert all(
            getattr(row, key) is None
            for key in (
                "kind",
                "locator",
                "note",
                "color",
                "style",
                "title",
                "client_data",
                "client_created_at",
                "file_sha256",
                "created_device_id",
                "total_progression",
            )
        )
        assert row.field_meta == {}
    unknown = edit(book, {}, action="delete")
    assert send(client, phone, unknown)["status"] == "applied"
    with Session(db_engine) as session:
        assert session.get(Annotation, (phone.user_id, UUID(unknown["id"]))) is None
    missing = highlight(book)
    missing["base_rev"] = deleted["rev"]
    assert send(client, phone, missing, epoch)["status"] == "gone"


def test_shared_metadata_conflict_union_and_private_favorites(
    client, db_engine, readers, epub_factory
):
    first, tablet, other, _ = readers
    book = upload(client, first, epub_factory)
    epoch = pull(client, first)["epoch"]
    # Missing field_meta on an extracted title means revision zero.
    a = send(
        client,
        other,
        edit(
            book, {"title": "First edit", "tags": ["sf"]}, kind="book", action="update"
        ),
    )
    assert a["status"] == "applied"
    b = send(
        client,
        first,
        edit(
            book,
            {"title": "Offline title", "tags": ["reread"]},
            kind="book",
            action="update",
        ),
    )
    assert b["status"] == "conflict"
    assert b["entity"]["data"]["title"] == "First edit"
    assert set(b["entity"]["data"]["tags"]) == {"sf", "reread"}
    tags = send(
        client, first, edit(book, {"tags": ["other"]}, kind="book", action="update")
    )
    assert tags["status"] == "applied"  # last writer is this device
    merged = send(
        client, other, edit(book, {"tags": ["sf"]}, kind="book", action="update")
    )
    assert merged["status"] == "merged"
    path = f"/v1/books/{book['id']}"
    favorite = send(
        client,
        first,
        edit(book, {"favorite": True}, kind="book_state", action="update"),
    )
    assert favorite["status"] == "applied"
    conflict = send(
        client,
        tablet,
        edit(book, {"favorite": False}, kind="book_state", action="update"),
    )
    assert conflict["status"] == "conflict"
    assert client.get(path, headers=first.headers).json()["favorite"] is True
    assert client.get(path, headers=other.headers).json()["favorite"] is False
    assert (
        len([c for c in pull(client, first)["changes"] if c["type"] == "book_state"])
        == 1
    )
    assert not any(c["type"] == "book_state" for c in pull(client, other)["changes"])
    # Metadata and private state allocate consecutive revs in one REST transaction.
    response = client.patch(
        path, headers=other.headers, json={"title": "Updated", "favorite": True}
    )
    assert response.status_code == 200, response.text
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        state = session.get(BookState, (other.user_id, row.id))
        assert state.rev == row.rev + 1
        assert session.get(SyncState, 1).head_rev == state.rev
    assert response.json()["favorite"] is True
    # If-Match targets only metadata; favorite remains last-writer-wins.
    response = client.patch(
        path, headers={**other.headers, "If-Match": '"0"'}, json={"favorite": False}
    )
    assert response.status_code == 200 and response.json()["favorite"] is False
    assert epoch == pull(client, first)["epoch"]


def test_rest_atomicity_annotations_and_book_patch(
    client, db_engine, readers, epub_factory
):
    phone, tablet, other, _ = readers
    book = upload(client, phone, epub_factory)
    path = f"/v1/books/{book['id']}"
    annotation = client.post(
        path + "/annotations", headers=phone.headers, json=highlight(book)["fields"]
    )
    assert annotation.status_code == 201, annotation.text
    original = annotation.json()
    target = f"/v1/annotations/{original['id']}"
    # Color conflicts, while note and client_data would otherwise apply.
    failed = client.patch(
        target,
        headers={**tablet.headers, "If-Match": '"0"'},
        json={"color": "green", "note": "tablet text", "client_data": {"new": True}},
    )
    assert failed.status_code == 409
    assert failed.json()["entity"] == original
    assert client.get(target, headers=phone.headers).json() == original
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).head_rev == original["rev"]
    successful = client.patch(target, headers=tablet.headers, json={"color": "green"})
    assert successful.status_code == 200 and successful.json()["color"] == "green"
    response = client.patch(path, headers=other.headers, json={"title": "Changed"})
    current = response.json()
    failed = client.patch(
        path,
        headers={**phone.headers, "If-Match": '"0"'},
        json={"title": "Offline", "description": "would apply", "favorite": True},
    )
    assert failed.status_code == 409 and failed.json()["entity"] == current
    assert client.get(path, headers=phone.headers).json() == current
    # Validation failure of the second entity rolls back metadata as well.
    invalid = client.patch(
        path, headers=phone.headers, json={"title": "Must rollback", "favorite": "yes"}
    )
    assert invalid.status_code == 422
    assert client.get(path, headers=phone.headers).json() == current
    removed = client.delete(
        path, headers={**phone.headers, "If-Match": f'"{current["rev"]}"'}
    )
    assert removed.status_code == 204
    epoch = pull(client, tablet)["epoch"]
    stale_restore = send(
        client,
        tablet,
        edit(
            book, {"removed": False}, kind="book", action="update", base=current["rev"]
        ),
        epoch,
    )
    assert stale_restore["status"] == "conflict"
    assert stale_restore["entity"]["data"]["removed"] is True
    # Removed books retain the user's annotations and accept their updates.
    assert client.get(target, headers=phone.headers).status_code == 200
    assert (
        client.patch(
            target, headers=phone.headers, json={"note": "still here"}
        ).status_code
        == 200
    )
    assert client.delete(target, headers=phone.headers).status_code == 204
    assert client.get(target, headers=phone.headers).status_code == 404


@pytest.mark.parametrize(
    "fields,code",
    [
        ({"kind": "note"}, "immutable_field"),
        ({"book_id": str(uuid4())}, "immutable_field"),
        ({"color": "x" * 33}, "validation_failed"),
        ({"style": "x" * 33}, "validation_failed"),
        ({"title": "not for highlights"}, "validation_failed"),
        ({"note": "é" * 32769}, "validation_failed"),
        ({"client_data": {"x": "x" * 16384}}, "validation_failed"),
        ({"locator": {"href": "chapter.xhtml"}}, "invalid_locator"),
        ({"locator": {"href": "/invalid"}}, "invalid_locator"),
        ({"locator": None}, "invalid_locator"),
    ],
)
def test_annotation_rejected_fields_are_atomic(
    client, readers, epub_factory, fields, code
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = highlight(book)
    initial = send(client, reader, op)
    rejected = send(client, reader, edit(book, fields, id=op["id"]))
    assert rejected["status"] == "rejected" and rejected["error"]["code"] == code
    row = client.get(f"/v1/annotations/{op['id']}", headers=reader.headers).json()
    assert row["rev"] == initial["rev"]
    assert row["client_created_at"] == op["fields"]["client_created_at"]


@pytest.mark.parametrize(
    "kind,extra,valid",
    [
        ("note", {"note": ""}, True),
        ("note", {}, False),
        ("note", {"note": None}, False),
        ("note", {"note": "text", "color": "red"}, False),
        ("bookmark", {"title": "chapter"}, True),
        ("bookmark", {"note": "not allowed"}, False),
        ("bookmark", {"style": "underline"}, False),
        ("highlight", {}, False),
    ],
)
def test_kind_validation(client, readers, epub_factory, kind, extra, valid):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = edit(book, {"kind": kind, "locator": {"href": "chapter.xhtml"}, **extra})
    result = send(client, reader, op)
    assert result["status"] == ("applied" if valid else "rejected")


def test_annotation_order_pagination_kind_markdown_and_search(
    client, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    path = f"/v1/books/{book['id']}/annotations"
    ids = []
    for progress in (None, 0.8, 0.1, 0.1, None):
        locator = {"href": "chapter.xhtml"}
        if progress is not None:
            locator["locations"] = {"totalProgression": progress}
        response = client.post(
            path,
            headers=reader.headers,
            json={
                "kind": "bookmark",
                "title": "Marker",
                "locator": locator,
            },
        )
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    params, seen = {"limit": 1}, []
    while True:
        response = client.get(path, headers=reader.headers, params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend(row["id"] for row in page["items"])
        if not page["next_page_token"]:
            break
        params["page_token"] = page["next_page_token"]
    assert seen == [ids[i] for i in (2, 3, 1, 0, 4)]
    assert client.get(path + "?kind=note", headers=reader.headers).json()["items"] == []
    note = client.post(
        path,
        headers=reader.headers,
        json={
            "kind": "note",
            "note": "My searchable note",
            "locator": {"href": "chapter.xhtml"},
        },
    ).json()
    assert (
        client.get("/v1/annotations?q=SEARCHABLE", headers=reader.headers).json()[
            "items"
        ][0]["id"]
        == note["id"]
    )
    markdown = client.get(path + "?format=markdown", headers=reader.headers)
    assert markdown.status_code == 200 and markdown.headers["content-type"].startswith(
        "text/markdown"
    )
    assert "# Sync book" in markdown.text and "My searchable note" in markdown.text
    assert markdown.text.count("## Bookmark") == 0
    assert markdown.text.count("## Marker") == 5
    assert (
        client.get(path + "?page_token=invalid", headers=reader.headers).status_code
        == 400
    )
    assert (
        client.get(
            f"/v1/books/{uuid4()}/annotations", headers=reader.headers
        ).status_code
        == 404
    )


def test_annotation_note_input_cap_and_merge_can_exceed_cap(
    client, readers, epub_factory
):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    op = highlight(book, note="a" * 65536)
    result = send(client, phone, op)
    assert result["status"] == "applied"
    merged = send(client, tablet, edit(book, {"note": "b" * 65536}, id=op["id"]))
    assert merged["status"] == "merged"
    assert len(merged["entity"]["data"]["note"].encode()) == 131074


def test_gone_targets_and_hash_resolution(client, db_engine, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = highlight(book)
    op.pop("book_id")
    op["book"] = {"sha256": book["file"]["sha256"].upper()}
    assert send(client, reader, op)["status"] == "applied"
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        from datetime import UTC, datetime

        row.purged_at = datetime.now(UTC)
        session.commit()
    for operation in (
        highlight(book),
        edit(book, {"color": "pink"}, id=op["id"]),
        edit(book, {"favorite": True}, kind="book_state", action="update"),
        edit(book, {"title": "gone"}, kind="book", action="update"),
    ):
        assert send(client, reader, operation)["status"] == "gone"
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(BookState)) == 0


def test_mixed_feed_paging_states_tombstones_and_same_uuid_per_user(
    client, db_engine, readers, epub_factory
):
    from datetime import UTC, datetime

    from booksync.sync.revisions import allocate_rev, lock_sync_state
    from booksync.sync.writes import write_fields

    first, _, other, _ = readers
    book = upload(client, first, epub_factory)
    annotation = highlight(book)
    assert send(client, first, annotation)["status"] == "applied"
    # Composite identity permits the other user to independently use this UUID.
    annotation["op_id"] = str(uuid4())
    annotation["fields"]["note"] = "other user's note"
    assert send(client, other, annotation)["status"] == "applied"
    state_op = edit(book, {"favorite": True}, kind="book_state", action="update")
    state_op.pop("book_id")
    state_op["book"] = {"sha256": book["file"]["sha256"]}
    assert send(client, first, state_op)["status"] == "applied"
    changes = []
    page = pull(client, first, limit=1)
    while True:
        changes.extend(page["changes"])
        if not page["has_more"]:
            break
        page = pull(client, first, cursor=page["cursor"], limit=1)
    assert [change["type"] for change in changes] == [
        "book",
        "annotation",
        "book_state",
    ]
    state = changes[-1]
    assert state["id"] == book["id"] and state["data"]["book_id"] == book["id"]
    assert state["data"]["favorite"] is True
    assert changes[1]["data"]["note"] == "original"
    # Exercise serialization/handling of a book-state tombstone; purge is 0010.
    with Session(db_engine) as session:
        lock_sync_state(session)
        row = session.get(BookState, (first.user_id, UUID(book["id"])))
        write_fields(
            session,
            row,
            {"favorite": None, "deleted_at": datetime.now(UTC), "field_meta": {}},
        )
        deleted_rev = row.rev
        session.commit()
    tombstone = pull(client, first, cursor=page["cursor"])["changes"][0]
    assert tombstone == {
        "type": "book_state",
        "id": book["id"],
        "rev": deleted_rev,
        "deleted": True,
        "data": {"book_id": book["id"]},
    }
    assert (
        client.get(f"/v1/books/{book['id']}", headers=first.headers).json()["favorite"]
        is False
    )
    # A fresh favorite write on a live book clears a prior removal tombstone.
    assert (
        send(
            client,
            first,
            edit(book, {"favorite": True}, kind="book_state", action="update"),
        )["status"]
        == "applied"
    )
    assert (
        client.get(f"/v1/books/{book['id']}", headers=first.headers).json()["favorite"]
        is True
    )
    # Unknown book ids are gone for metadata too.
    missing_book = edit(
        book, {"title": "missing"}, kind="book", action="update", id=str(uuid4())
    )
    assert send(client, first, missing_book)["status"] == "gone"
    # A later valid operation still runs after a malformed book patch.
    bad = edit(book, {"title": None}, kind="book", action="update")
    good = edit(book, {"description": "valid next op"}, kind="book", action="update")
    results = push(client, first, bad, good).json()["results"]
    assert [result["status"] for result in results] == ["rejected", "applied"]
    with Session(db_engine) as session:
        lock_sync_state(session)
        # All feed writers continue from the same singleton counter.
        assert allocate_rev(session) == results[-1]["rev"] + 1
        session.rollback()


@pytest.mark.parametrize("header", ["1", 'W/"1"', '"-1"', '"text"'])
def test_invalid_if_match_rejected_without_writes(
    client, readers, epub_factory, header
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    path = f"/v1/books/{book['id']}"
    headers = {**reader.headers, "If-Match": header}
    assert client.patch(path, headers=headers, json={"title": "bad"}).status_code == 400
    assert client.delete(path, headers=headers).status_code == 400
    current = client.get(path, headers=reader.headers).json()
    assert current["rev"] == book["rev"] and current["removed"] is False


def test_numeric_conflicts_are_json_serializable(client, readers, epub_factory):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    initial = edit(book, {"series_index": 1.5}, kind="book", action="update")
    assert send(client, phone, initial)["status"] == "applied"
    conflict = send(
        client, tablet, edit(book, {"series_index": 2.5}, kind="book", action="update")
    )
    assert conflict["status"] == "conflict"
    assert conflict["conflicts"] == [
        {"field": "series_index", "server": 1.5, "yours": 2.5}
    ]
