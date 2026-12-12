import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sync_sim import SyncClient
from test_sync import operation, pull, push, upload
from test_sync import readers as sync_readers

from booksync.cli import main
from booksync.models import (
    Annotation,
    AppliedOp,
    Blob,
    Book,
    BookFile,
    BookState,
    DevicePosition,
    Position,
    SyncState,
    Token,
)
from booksync.storage import BlobStore
from booksync.sync.edits import MAX_AUTHORS, MAX_TAGS
from booksync.sync.prune import prune

readers = sync_readers


def annotation(book, **fields):
    return dict(
        kind="highlight",
        locator={"href": "OEBPS/chapter.xhtml", "text": {"highlight": "A tiny"}},
        file_sha256=book["file"]["sha256"],
        **fields,
    )


def expire(db_engine, *, days=181):
    with Session(db_engine) as session:
        for model, column in (
            (Book, "purged_at"),
            (Annotation, "deleted_at"),
            (BookState, "deleted_at"),
            (Position, "deleted_at"),
        ):
            for row in session.scalars(
                select(model).where(getattr(model, column).is_not(None))
            ):
                setattr(row, column, datetime.now(UTC) - timedelta(days=days))
        session.commit()


def test_tag_nul_is_validation_error(client, readers):
    response = client.get(
        "/v1/books", headers=readers[0].headers, params={"tag": "\x00"}
    )
    assert response.status_code == 422


@pytest.mark.parametrize("field", ["tags", "authors"])
def test_metadata_collection_limits(client, readers, epub_factory, field):
    book = upload(client, readers[0], epub_factory)
    values = [
        str(i) if field == "tags" else {"name": str(i)}
        for i in range(MAX_TAGS + 1 if field == "tags" else MAX_AUTHORS + 1)
    ]
    limit = len(values) - 1
    path = f"/v1/books/{book['id']}"
    assert (
        client.patch(path, headers=readers[0].headers, json={field: values}).status_code
        == 422
    )
    assert (
        client.patch(
            path, headers=readers[0].headers, json={field: values[:limit]}
        ).status_code
        == 200
    )
    op = dict(
        op_id=str(uuid4()),
        type="book",
        action="update",
        id=book["id"],
        base_rev=0,
        fields={field: values},
    )
    assert push(client, readers[0], op).json()["results"][0]["status"] == "rejected"
    if field == "tags":
        # Independently valid concurrent sets must not grow the stored union
        # beyond the same cap, and REST failures must leave the book unchanged.
        op["fields"] = {"tags": ["extra"]}
        result = push(client, readers[1], op).json()["results"][0]
        assert result["status"] == "rejected"
        assert (
            len(client.get(path, headers=readers[0].headers).json()["tags"]) == MAX_TAGS
        )


def test_shared_remove_unremove_purge_and_token_kind(
    client, db_engine, readers, epub_factory
):
    first, _, second, _ = readers
    book = upload(client, first, epub_factory)
    sims = [SyncClient(client, who) for who in (first, second)]
    for sim in sims:
        sim.pull()
        sim.edit(
            "annotation",
            str(uuid4()),
            annotation(book, note="private"),
            book_id=book["id"],
        )
        sim.edit("book_state", book["id"], {"favorite": True})
        sim.edit("position", book["id"], operation(book)["fields"])
        sim.sync()
    before = deepcopy(sims[1].live())
    path = f"/v1/books/{book['id']}"
    assert client.delete(path, headers=first.headers).status_code == 204
    sims[1].pull()
    assert sims[1].rows[("book", book["id"])]["data"]["removed"] is True
    for key in before:
        if key[0] != "book":
            assert sims[1].rows[key] == before[key]
    assert (
        client.patch(path, headers=first.headers, json={"removed": False}).status_code
        == 200
    )
    sims[1].pull()
    for key in before:
        if key[0] != "book":
            assert sims[1].rows[key] == before[key]
    with Session(db_engine) as session:
        session.get(Token, first.token_id).kind = "api"
        session.commit()
    assert client.delete(path, headers=first.headers).status_code == 204
    denied = client.delete(path, headers=first.headers, params={"purge": True})
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden"
    # Any household user with a device token may purge.
    head = pull(client, second)["head_rev"]
    stale = client.delete(
        path, headers={**second.headers, "If-Match": '"0"'}, params={"purge": True}
    )
    assert stale.status_code == 409
    assert pull(client, second)["head_rev"] == head
    assert (
        client.delete(path, headers=second.headers, params={"purge": True}).status_code
        == 204
    )
    with Session(db_engine) as session:
        rows = [session.get(Book, UUID(book["id"]))]
        for model in (Annotation, BookState, Position):
            rows.extend(session.scalars(select(model)))
        assert sorted(row.rev for row in rows) == list(range(head + 1, head + 8))
        assert rows[0].title is None and rows[0].cover_sha256 is None
        for row in rows[1:]:
            assert row.deleted_at is not None
            if isinstance(row, Annotation):
                assert row.note is None and row.kind is None and row.client_data is None
            if isinstance(row, Position):
                assert row.locator is None and row.device_id is None
            if isinstance(row, BookState):
                assert row.favorite is None
        assert session.scalar(select(func.count()).select_from(DevicePosition)) == 0
        assert session.scalar(select(func.count()).select_from(BookFile)) == 0
    for sim in sims:
        sim.pull(limit=1)
        assert sim.live() == {}
    assert (
        push(client, second, operation(book)).json()["results"][0]["status"] == "gone"
    )
    new = upload(client, second, epub_factory)
    assert new["id"] != book["id"]


def test_prune_highest_child_revision_retention_and_gc(
    client, db_engine, readers, epub_factory
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    sim = SyncClient(client, reader)
    sim.pull()
    sim.edit("annotation", str(uuid4()), annotation(book), book_id=book["id"])
    sim.edit("position", book["id"], operation(book)["fields"])
    sim.edit("book_state", book["id"], {"favorite": True})
    sim.sync()
    old_cursor = sim.cursor
    kept = upload(client, reader, epub_factory, "Referenced file")
    assert (
        client.delete(
            f"/v1/books/{book['id']}?purge=true", headers=reader.headers
        ).status_code
        == 204
    )
    highest = pull(client, reader)["head_rev"]
    settings = client.app.state.settings
    with Session(db_engine) as session:
        assert prune(session, settings)["books"] == 0
    expire(db_engine)
    store = BlobStore(settings.data_dir)
    old = datetime.now(UTC) - timedelta(hours=2)
    digests = ["a" * 64, "b" * 64, "c" * 64, "d" * 64]
    with Session(db_engine) as session:
        session.get(Blob, book["file"]["sha256"]).created_at = old
        session.get(Blob, kept["file"]["sha256"]).created_at = old
        for digest in digests[:3]:
            session.add(
                Blob(
                    sha256=digest,
                    size=4,
                    media_type="image/png",
                    created_at=old if digest != digests[1] else datetime.now(UTC),
                )
            )
        session.flush()
        # A cover-only reference must keep a blob alive.
        live = Book(
            tenant_id=reader.tenant_id,
            rev=highest + 1,
            title="Live",
            sort_title="Live",
            cover_sha256=digests[2],
        )
        session.add(live)
        session.get(SyncState, 1).head_rev = highest + 1
        for row in session.scalars(select(AppliedOp)):
            row.created_at = datetime.now(UTC) - timedelta(days=31)
        session.add(
            AppliedOp(
                user_id=reader.user_id,
                tenant_id=reader.tenant_id,
                op_id=uuid4(),
                payload_hash=b"x" * 32,
                result={},
            )
        )
        session.commit()
    for digest in digests:
        path = store.path(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
        os.utime(path, (old.timestamp(), old.timestamp()))
    with Session(db_engine) as session:
        result = prune(session, settings)
        assert result == {
            "collection_members": 0,
            "collections": 0,
            "user_prefs": 0,
            "annotations": 1,
            "book_states": 1,
            "positions": 1,
            "books": 1,
            "team_visibility_tombstones": 0,
            "applied_ops": 3,
            "blobs": 2,
        }
        assert session.get(SyncState, 1).min_valid_rev == highest
        assert session.get(Blob, book["file"]["sha256"]) is None
        assert session.get(Blob, kept["file"]["sha256"]) is not None
        assert session.scalar(select(func.count()).select_from(AppliedOp)) == 1
        # Never lower the minimum on a no-op sweep.
        prune(session, settings)
        assert session.get(SyncState, 1).min_valid_rev == highest
    assert not store.path(digests[0]).exists() and not store.path(digests[3]).exists()
    assert store.path(digests[1]).exists() and store.path(digests[2]).exists()
    response = client.get(
        "/v1/sync/changes", headers=reader.headers, params={"cursor": old_cursor}
    )
    assert response.status_code == 410 and response.json()["reason"] == "pruned"


def test_pruned_resync_preserves_outbox_and_completes_pages(
    client, db_engine, readers, epub_factory
):
    sim = SyncClient(client, readers[0])
    books = [sim.upload(epub_factory(f"Book {i}")) for i in range(4)]
    sim.pull()
    lost = str(uuid4())
    sim.edit("annotation", lost, annotation(books[0]), book_id=books[0]["id"])
    sim.sync()
    other = SyncClient(client, readers[1])
    other.pull()
    other.edit("annotation", lost, delete=True)
    other.sync()
    expire(db_engine)
    with Session(db_engine) as session:
        prune(session, client.app.state.settings)
    fresh = str(uuid4())
    sim.edit("annotation", fresh, annotation(books[1]), book_id=books[1]["id"])
    queued = deepcopy(sim.outbox)
    sim.pull(limit=1)
    assert sim.recoveries == ["pruned"]
    assert ("annotation", lost) not in sim.rows
    assert ("annotation", fresh) in sim.rows and sim.outbox == queued
    # The first snapshot page ends below min_valid_rev. Its final cursor must
    # still be valid for the next incremental request.
    sim.pull(limit=1)
    sim.sync()
    assert not sim.outbox
    assert ("annotation", fresh) in sim.live()


def test_cli_reset_epoch_and_prune(client, db_engine, readers, monkeypatch, capsys):
    sim = SyncClient(client, readers[0])
    sim.pull()
    old = sim.epoch
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", db_engine.url.render_as_string(hide_password=False)
    )
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", str(client.app.state.settings.data_dir))
    assert main(["sync", "reset-epoch"]) == 0
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).epoch != old
        assert session.get(SyncState, 1).head_rev == 0
    sim.pull()
    assert sim.recoveries == ["epoch_changed"]
    assert main(["sync", "prune"]) == 0
    assert "Sync epoch reset completed." in capsys.readouterr().out


def test_prune_rolls_back_tombstones_and_watermark_together(
    client, db_engine, readers, epub_factory, monkeypatch
):
    from sqlalchemy import event

    book = upload(client, readers[0], epub_factory)
    sim = SyncClient(client, readers[0])
    sim.pull()
    identity = str(uuid4())
    sim.edit("annotation", identity, annotation(book), book_id=book["id"])
    sim.sync()
    sim.edit("annotation", identity, delete=True)
    sim.sync()
    expire(db_engine)

    def fail_after_deletes(connection, cursor, statement, parameters, context, many):
        if statement.startswith("UPDATE sync_state SET min_valid_rev"):
            raise RuntimeError("simulated interrupted prune")

    event.listen(db_engine, "before_cursor_execute", fail_after_deletes)
    try:
        with (
            pytest.raises(RuntimeError, match="interrupted prune"),
            Session(db_engine) as session,
        ):
            prune(session, client.app.state.settings)
    finally:
        event.remove(db_engine, "before_cursor_execute", fail_after_deletes)
    with Session(db_engine) as session:
        assert session.get(Annotation, (readers[0].user_id, UUID(identity))).deleted_at
        assert session.get(SyncState, 1).min_valid_rev == 0
        assert prune(session, client.app.state.settings)["annotations"] == 1
        assert session.get(SyncState, 1).min_valid_rev > 0


def test_daily_prune_job_uses_app_database(
    client, db_engine, readers, epub_factory, monkeypatch
):
    import threading

    from fastapi.testclient import TestClient

    from booksync import jobs
    from booksync.main import create_app

    book = upload(client, readers[0], epub_factory)
    client.delete(f"/v1/books/{book['id']}?purge=true", headers=readers[0].headers)
    expire(db_engine)
    ran = threading.Event()
    intervals = []
    original_run = jobs._run

    async def inspect_job(job):
        intervals.append((job.name, job.interval))
        await original_run(job)

    def record_prune(session, settings):
        prune(session, settings)
        ran.set()

    monkeypatch.setattr(jobs, "_run", inspect_job)
    monkeypatch.setattr(jobs, "prune", record_prune)
    settings = client.app.state.settings.model_copy(update={"jobs_enabled": True})
    with TestClient(create_app(settings)):
        assert ran.wait(timeout=3)
    assert ("sync-prune", 86400) in intervals
    with Session(db_engine) as session:
        assert session.get(Book, UUID(book["id"])) is None
        assert session.get(SyncState, 1).min_valid_rev > 0


def test_reimport_cannot_lose_blob_to_concurrent_gc(
    client, db_engine, readers, epub_factory, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Event

    import booksync.library.upload as uploads

    reader = readers[0]
    book = upload(client, reader, epub_factory)
    client.delete(f"/v1/books/{book['id']}?purge=true", headers=reader.headers)
    settings = client.app.state.settings
    target = BlobStore(settings.data_dir).path(book["file"]["sha256"])
    with Session(db_engine) as session:
        session.get(Blob, book["file"]["sha256"]).created_at = datetime.now(
            UTC
        ) - timedelta(hours=2)
        session.commit()
    gc_at_unlink, upload_at_lock, finish_gc = Event(), Event(), Event()
    original_unlink, original_lock = Path.unlink, uploads.lock_sync_state

    def paused_unlink(path, *args, **kwargs):
        if path == target:
            gc_at_unlink.set()
            assert finish_gc.wait(timeout=5)
        return original_unlink(path, *args, **kwargs)

    def observed_lock(session):
        upload_at_lock.set()
        original_lock(session)

    def collect():
        with Session(db_engine) as session:
            prune(session, settings)

    monkeypatch.setattr(Path, "unlink", paused_unlink)
    monkeypatch.setattr(uploads, "lock_sync_state", observed_lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        gc = pool.submit(collect)
        try:
            assert gc_at_unlink.wait(timeout=5)
            imported = pool.submit(upload, client, reader, epub_factory)
            assert upload_at_lock.wait(timeout=5)
        finally:
            finish_gc.set()
        gc.result(timeout=5)
        new = imported.result(timeout=5)
    assert new["id"] != book["id"]
    response = client.get(f"/v1/books/{new['id']}/file", headers=reader.headers)
    assert response.status_code == 200 and response.content == epub_factory("Sync book")


def test_over_long_tag_and_author_text_is_422(client, readers, epub_factory):
    book = upload(client, readers[0], epub_factory)
    path = f"/v1/books/{book['id']}"
    for body in (
        {"tags": ["x" * 257]},
        {"authors": [{"name": "x" * 257}]},
        {"authors": [{"name": "ok", "role": "x" * 257}]},
    ):
        response = client.patch(path, headers=readers[0].headers, json=body)
        assert response.status_code == 422
    ok = {"tags": ["x" * 256], "authors": [{"name": "y" * 256}]}
    assert client.patch(path, headers=readers[0].headers, json=ok).status_code == 200


def test_push_over_long_tag_and_author_text_is_rejected(client, readers, epub_factory):
    book = upload(client, readers[0], epub_factory)
    for fields in (
        {"tags": ["x" * 257]},
        {"authors": [{"name": "x" * 257}]},
        {"authors": [{"name": "ok", "sort_name": "x" * 257}]},
        {"authors": [{"name": "ok", "role": "x" * 257}]},
    ):
        op = dict(
            op_id=str(uuid4()),
            type="book",
            action="update",
            id=book["id"],
            base_rev=0,
            fields=fields,
        )
        assert push(client, readers[0], op).json()["results"][0]["status"] == "rejected"
    path = f"/v1/books/{book['id']}"
    assert client.get(path, headers=readers[0].headers).json()["rev"] == book["rev"]


def test_tag_union_of_exactly_the_cap_succeeds_and_one_more_is_rejected(
    client, readers, epub_factory
):
    book = upload(client, readers[0], epub_factory)
    path = f"/v1/books/{book['id']}"
    first = [str(i) for i in range(MAX_TAGS - 1)]
    assert (
        client.patch(path, headers=readers[0].headers, json={"tags": first}).status_code
        == 200
    )

    def tags_op(tags):
        return dict(
            op_id=str(uuid4()),
            type="book",
            action="update",
            id=book["id"],
            base_rev=0,
            fields={"tags": tags},
        )

    # 63 stored + 1 concurrent new tag = exactly 64: accepted, union stored.
    result = push(client, readers[1], tags_op(["fits"])).json()["results"][0]
    assert result["status"] in {"applied", "merged"}
    stored = client.get(path, headers=readers[0].headers).json()["tags"]
    assert len(stored) == MAX_TAGS and "fits" in stored
    # One more concurrent tag would make 65: rejected, nothing stored.
    result = push(client, readers[0], tags_op(["one-too-many"])).json()["results"][0]
    assert result["status"] == "rejected"
    stored = client.get(path, headers=readers[0].headers).json()["tags"]
    assert len(stored) == MAX_TAGS and "one-too-many" not in stored
