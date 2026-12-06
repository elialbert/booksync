"""Deterministic offline/replay/restore scenarios against the real app."""

import random
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session
from sync_sim import SyncClient
from test_sync import operation, pull
from test_sync import readers as sync_readers
from test_tombstones import annotation

from booksync.auth.tokens import mint_token
from booksync.cli import main
from booksync.models import (
    Annotation,
    AppliedOp,
    Book,
    BookFile,
    BookState,
    Device,
    DevicePosition,
    Position,
    SyncState,
)

readers = sync_readers


def third_reader(db_engine, first):
    with Session(db_engine) as session:
        device = Device(user_id=first.user_id, name="Third device", platform="ios")
        session.add(device)
        session.flush()
        secret, token = mint_token(session, user_id=first.user_id, device_id=device.id)
        session.commit()
        return SimpleNamespace(
            headers={"Authorization": f"Bearer {secret}"},
            user_id=first.user_id,
            device_id=device.id,
            token_id=token.id,
        )


def settle(sims):
    for sim in sims:
        sim.sync()
    # Simulate each reader explicitly answering any position offers with Stay.
    # Later devices may now see a newer position, which a clean pull adopts.
    for sim in sims:
        sim.pull()
        sim.answer_offers()
        sim.sync()
    for sim in sims:
        sim.pull()
    expected = SyncClient(sims[0].http, sims[0].reader)
    expected.pull()
    for sim in sims:
        assert not sim.outbox and not sim.offers
        assert sim.live() == expected.live()


@pytest.mark.parametrize("seed", range(20))
def test_random_offline_interleavings(client, db_engine, readers, epub_factory, seed):
    rng = random.Random(seed)
    people = list(readers[:2])
    if seed % 2:
        people.append(third_reader(db_engine, readers[0]))
    sims = [SyncClient(client, who) for who in people]
    book = sims[0].upload(epub_factory("Convergence"))
    for sim in sims:
        sim.pull()
    for step in range(200):
        sim = rng.choice(sims)
        action = rng.randrange(10)
        known = [key[1] for key, row in sim.live().items() if key[0] == "annotation"]
        if action < 2 or not known:
            identity = str(uuid4())
            sim.edit(
                "annotation",
                identity,
                annotation(book, note=f"note {step}"),
                book_id=book["id"],
            )
        elif action == 2:
            identity = rng.choice(known)
            sim.edit("annotation", identity, {"note": f"edit {step}"})
        elif action == 3:
            sim.edit("annotation", rng.choice(known), delete=True)
        elif action == 4:
            sim.edit(
                "position", book["id"], operation(book, progress=rng.random())["fields"]
            )
        elif action == 5:
            sim.edit(
                "book",
                book["id"],
                {"title": f"Title {step}", "removed": rng.choice([True, False])},
            )
        elif action == 6:
            sim.edit("book_state", book["id"], {"favorite": rng.choice([True, False])})
        elif action == 7:
            sim.pull(limit=7)
        elif action == 8:
            sim.push(crash=step % 3 == 0)
        else:
            sim.sync()
    settle(sims)


def test_crash_replay_and_atomic_cursor(client, db_engine, readers, epub_factory):
    sim = SyncClient(client, readers[0])
    book = sim.upload(epub_factory())
    sim.pull()
    identity = str(uuid4())
    sent = sim.edit(
        "annotation", identity, annotation(book, note="first"), book_id=book["id"]
    )
    response = sim.push(crash=True)
    assert response.status_code == 200
    first = deepcopy(sent)
    # A later edit is a new operation, even though the first result was lost.
    sim.edit("annotation", identity, {"note": "second"})
    response = sim.push()
    assert response.json()["results"][0]["replayed"] is True
    assert sim.sent[first["op_id"]] == first
    saved = deepcopy((sim.rows, sim.baselines, sim.cursor, sim.epoch))
    page = sim.pull(crash=True)
    assert page["changes"]
    assert (sim.rows, sim.baselines, sim.cursor, sim.epoch) == saved
    sim.pull()
    with Session(db_engine) as session:
        assert (
            session.get(Annotation, (readers[0].user_id, UUID(identity))).note
            == "second"
        )
    settle([sim, SyncClient(client, readers[1])])


def test_background_positions_keep_local_and_record_offer(
    client, readers, epub_factory
):
    first, second = [SyncClient(client, who) for who in readers[:2]]
    book = first.upload(epub_factory())
    for sim in (first, second):
        sim.pull()
    first.edit("position", book["id"], operation(book, progress=0.2)["fields"])
    first.sync()
    second.pull()
    first.edit("position", book["id"], operation(book, progress=0.4)["fields"])
    local = deepcopy(first.rows[("position", book["id"])]["data"]["locator"])
    second.edit("position", book["id"], operation(book, progress=0.8)["fields"])
    second.sync()
    first.pull()
    key = "position", book["id"]
    assert first.rows[key]["data"]["locator"] == local
    assert first.offers[key]["data"]["locator"]["locations"]["totalProgression"] == 0.8
    first.push()
    assert first.rows[key]["data"]["locator"] == local
    first.pull()
    assert first.rows[key]["data"]["locator"] == local
    settle([first, second])


@pytest.mark.parametrize("in_flight", [False, True])
def test_restore_rebuilds_fresh_ops_and_uploads_missing_books(
    client, db_engine, readers, epub_factory, monkeypatch, in_flight
):
    sim = SyncClient(client, readers[0])
    original = sim.upload(epub_factory("Before backup"))
    sim.pull()
    old_id = str(uuid4())
    sim.edit(
        "annotation",
        old_id,
        annotation(original, note="backup"),
        book_id=original["id"],
    )
    sim.sync()
    backup_rev = pull(client, readers[0])["head_rev"]
    lost_book = sim.upload(epub_factory("After backup"))
    sim.pull()
    lost_id = str(uuid4())
    sim.edit(
        "annotation",
        lost_id,
        annotation(lost_book, note="first"),
        book_id=lost_book["id"],
    )
    sim.edit("position", lost_book["id"], operation(lost_book)["fields"])
    sim.edit("book_state", lost_book["id"], {"favorite": True})
    sim.push(crash=in_flight)
    if not in_flight:
        sim.pull()
    sim.edit("annotation", lost_id, {"note": "last local copy"})
    # Also preserve a pending edit and pending delete for snapshot-seen rows.
    sim.edit("book", original["id"], {"title": "local title"})
    sim.edit("annotation", old_id, delete=True)
    prior_ops = {op["op_id"] for op in sim.outbox} | set(sim.sent)
    old_epoch = sim.epoch
    with Session(db_engine) as session:
        # Simulate a backup restoring all feed data and its counter. Keep the
        # old applied_ops deliberately, to catch accidentally reused op ids.
        for model in (DevicePosition, Position, BookState, Annotation):
            session.execute(delete(model).where(model.book_id == UUID(lost_book["id"])))
        session.execute(
            delete(BookFile).where(BookFile.book_id == UUID(lost_book["id"]))
        )
        session.execute(delete(Book).where(Book.id == UUID(lost_book["id"])))
        session.get(SyncState, 1).head_rev = backup_rev
        session.commit()
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", db_engine.url.render_as_string(hide_password=False)
    )
    assert main(["sync", "reset-epoch"]) == 0
    # Old-epoch writes are rejected as a whole before idempotency or any op.
    response = client.post(
        "/v1/sync/push",
        headers=readers[0].headers,
        json={"epoch": old_epoch, "ops": deepcopy(sim.outbox)},
    )
    assert response.status_code == 410 and response.json()["reason"] == "epoch_changed"
    assert pull(client, readers[0])["head_rev"] == backup_rev
    sim.push()  # 410 triggers snapshot and a fresh outbox; no implicit retry.
    assert sim.recoveries == ["epoch_changed"]
    assert sim.epoch != old_epoch
    assert prior_ops.isdisjoint(op["op_id"] for op in sim.outbox)
    assert all(op["base_rev"] == 0 for op in sim.outbox)
    rebound = [
        row
        for key, row in sim.rows.items()
        if key[0] == "book"
        and row["data"]["file"]["sha256"] == lost_book["file"]["sha256"]
    ]
    assert len(rebound) == 1 and rebound[0]["id"] != lost_book["id"]
    assert any("book" in op for op in sim.outbox if op["type"] == "annotation")
    sim.sync()
    assert not sim.outbox
    assert sim.rows[("annotation", lost_id)]["data"]["note"] == "last local copy"
    assert ("annotation", old_id) not in sim.live()
    settle([sim, SyncClient(client, readers[1])])


def test_restore_without_reset_uses_epoch_changed(
    client, db_engine, readers, epub_factory
):
    sim = SyncClient(client, readers[0])
    book = sim.upload(epub_factory())
    sim.pull()
    backup = pull(client, readers[0])["head_rev"]
    identity = str(uuid4())
    sim.edit("annotation", identity, annotation(book), book_id=book["id"])
    sim.sync()
    with Session(db_engine) as session:
        session.execute(delete(Annotation))
        session.execute(delete(AppliedOp))
        session.get(SyncState, 1).head_rev = backup
        session.commit()
    sim.pull()
    assert sim.recoveries == ["epoch_changed"]
    assert ("annotation", identity) in sim.live()
    assert len(sim.outbox) == 1 and sim.outbox[0]["base_rev"] == 0
    sim.sync()
    assert not sim.outbox
    settle([sim])


def test_pull_preserves_dirty_fields_and_never_echoes_clean_rows(
    client, readers, epub_factory
):
    first, second = [SyncClient(client, who) for who in readers[:2]]
    book = first.upload(epub_factory())
    first.pull()
    identity = str(uuid4())
    first.edit(
        "annotation",
        identity,
        annotation(book, note="original", color="yellow"),
        book_id=book["id"],
    )
    first.sync()
    second.pull()
    first.edit("annotation", identity, {"color": "green"})
    second.edit("annotation", identity, {"note": "other device"})
    second.sync()
    queued = deepcopy(first.outbox)
    first.pull(limit=1)
    key = "annotation", identity
    assert first.rows[key]["data"]["color"] == "green"
    assert first.rows[key]["data"]["note"] == "other device"
    assert first.baselines[key]["data"]["color"] == "yellow"
    assert first.outbox == queued
    first.sync()
    second.pull()
    assert not second.outbox
    head = pull(client, readers[0])["head_rev"]
    second.sync()
    assert pull(client, readers[0])["head_rev"] == head
    settle([first, second])
