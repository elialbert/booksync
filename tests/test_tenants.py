"""Tenant isolation (§3.1) and teammate visibility (§7.4, §11).

Isolation is the top property: nothing owned by one tenant (books, rows, blobs,
search hits, feed entries, replayed results) may be readable from another.
"""

import base64
import hashlib
import io
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from test_cli import cli_database as _cli_database
from test_migrations import ALEMBIC_INI
from test_search import query, sweep
from test_search import search_epub as _search_epub
from test_search import upload as search_upload
from test_sync import operation, pull, push, upload
from test_tombstones import annotation

from booksync.auth.tokens import mint_token
from booksync.cli import main
from booksync.models import (
    Device,
    Position,
    TeamVisibilityTombstone,
    Tenant,
    User,
)
from booksync.sync.prune import prune
from booksync.tenants import remove_member

cli_database = _cli_database
search_epub = _search_epub


def make_reader(session, tenant, name):
    user = User(username=name, password_hash="unused", tenant_id=tenant.id)
    session.add(user)
    session.flush()
    device = Device(user_id=user.id, name=f"{name} phone", platform="ios")
    session.add(device)
    session.flush()
    secret, token = mint_token(session, user_id=user.id, device_id=device.id)
    session.flush()
    return SimpleNamespace(
        headers={"Authorization": f"Bearer {secret}"},
        user_id=user.id,
        device_id=device.id,
        token_id=token.id,
        tenant_id=tenant.id,
        name=name,
    )


@pytest.fixture
def tenants(db_engine):
    """`alpha` (a0, a1) and `beta` (b0)."""
    with Session(db_engine) as session:
        alpha = Tenant(name="alpha", team_reseed_epoch=1)
        beta = Tenant(name="beta", team_reseed_epoch=1)
        session.add_all([alpha, beta])
        session.flush()
        people = SimpleNamespace(
            a0=make_reader(session, alpha, "a0"),
            a1=make_reader(session, alpha, "a1"),
            b0=make_reader(session, beta, "b0"),
            alpha=alpha.id,
            beta=beta.id,
        )
        session.commit()
    return people


def annotation_op(book, annotation_id=None, **fields):
    return {
        "op_id": str(uuid4()),
        "type": "annotation",
        "action": "upsert",
        "id": annotation_id or str(uuid4()),
        "book_id": book["id"],
        "base_rev": 0,
        "fields": annotation(book, **fields),
    }


def applied(response):
    assert response.status_code == 200, response.text
    results = response.json()["results"]
    assert [row["status"] for row in results] == ["applied"] * len(results), results
    return results


def team_feed(client, reader, *, status=200, **params):
    response = client.get("/v1/team/changes", headers=reader.headers, params=params)
    assert response.status_code == status, response.text
    return response.json()


def team_drain(client, reader, cursor=None, limit=500):
    changes = []
    while True:
        params = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        page = team_feed(client, reader, **params)
        changes += page["changes"]
        cursor = page["cursor"]
        if not page["has_more"]:
            return changes, cursor


def cursor_kind(cursor):
    raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    return raw.split(":")[0]


# --- Cross-tenant isolation -------------------------------------------------


def test_books_and_rows_are_invisible_across_tenants(client, tenants, epub_factory):
    a0, b0 = tenants.a0, tenants.b0
    book = upload(client, a0, epub_factory, "Alpha book")
    applied(push(client, a0, operation(book)))
    note = annotation_op(book, note="alpha secret")
    applied(push(client, a0, note))

    assert client.get("/v1/books", headers=b0.headers).json()["items"] == []
    for path in (
        f"/v1/books/{book['id']}",
        f"/v1/books/{book['id']}/file",
        f"/v1/books/{book['id']}/cover",
        f"/v1/books/{book['id']}/positions",
        f"/v1/books/{book['id']}/annotations",
        f"/v1/books/{book['id']}/team/positions",
        f"/v1/books/{book['id']}/team/annotations",
        f"/v1/annotations/{note['id']}",
    ):
        assert client.get(path, headers=b0.headers).status_code == 404, path
    assert client.get("/v1/annotations", headers=b0.headers).json()["items"] == []
    assert (
        client.patch(
            f"/v1/books/{book['id']}", headers=b0.headers, json={"title": "Stolen"}
        ).status_code
        == 404
    )
    assert (
        client.delete(f"/v1/books/{book['id']}", headers=b0.headers).status_code == 404
    )

    # Writes naming another tenant's book or annotation id are `gone`.
    results = push(
        client,
        b0,
        operation(book),
        {**annotation_op(book), "id": note["id"]},
    ).json()["results"]
    assert [row["status"] for row in results] == ["gone", "gone"]
    assert all("entity" not in row for row in results)
    # A hash reference only matches the caller's own library.
    by_hash = operation(book)
    del by_hash["book_id"]
    by_hash["book"] = {"sha256": book["file"]["sha256"]}
    assert push(client, b0, by_hash).json()["results"][0]["error"]["code"] == (
        "book_not_found"
    )
    # Alpha's data is untouched.
    assert (
        client.get(f"/v1/books/{book['id']}", headers=a0.headers).json()["title"]
        == "Alpha book"
    )


def test_shared_blob_is_never_a_cross_tenant_dedup(
    client, db_engine, tenants, epub_factory
):
    a0, b0 = tenants.a0, tenants.b0
    data = epub_factory("Same bytes")
    sha = hashlib.sha256(data).hexdigest()

    def post(reader):
        response = client.post(
            "/v1/books",
            headers=reader.headers,
            files={"file": ("same.epub", data, "application/epub+zip")},
        )
        assert response.status_code == 201, response.text
        return response.json()

    alpha = post(a0)
    # Beta's resumable upload of the same hash must not short-circuit to alpha's.
    started = client.post(
        "/v1/uploads",
        headers=b0.headers,
        json={"sha256": sha, "size": len(data), "filename": "same.epub"},
    )
    assert started.status_code == 201, started.text
    assert "book" not in started.json()
    assert (
        client.delete(
            f"/v1/uploads/{started.json()['id']}", headers=b0.headers
        ).status_code
        == 204
    )
    beta = post(b0)
    assert beta["deduplicated"] is False
    assert beta["book"]["id"] != alpha["book"]["id"]
    assert beta["book"]["file"]["sha256"] == alpha["book"]["file"]["sha256"] == sha
    # Beta's upload session ids are invisible to alpha.
    other = client.post(
        "/v1/uploads",
        headers=b0.headers,
        json={"sha256": "0" * 64, "size": 10, "filename": "x.epub"},
    ).json()
    assert client.head(
        f"/v1/uploads/{other['id']}", headers=a0.headers
    ).status_code == (404)

    # Purging alpha's copy keeps the shared blob for beta.
    assert (
        client.delete(
            f"/v1/books/{alpha['book']['id']}?purge=true", headers=a0.headers
        ).status_code
        == 204
    )
    with Session(db_engine) as session:
        prune(session, client.app.state.settings)
    file = client.get(f"/v1/books/{beta['book']['id']}/file", headers=b0.headers)
    assert file.status_code == 200
    assert file.content == data
    # Re-uploading to alpha creates a fresh alpha book, never beta's.
    again = post(a0)
    assert again["book"]["id"] not in {alpha["book"]["id"], beta["book"]["id"]}


def test_search_is_tenant_scoped(client, db_engine, tenants, search_epub):
    a0, b0 = tenants.a0, tenants.b0
    book = search_upload(client, a0, search_epub())
    sweep(client, db_engine)
    assert query(client, a0)["hits"]
    result = query(client, b0)
    assert result["hits"] == []
    assert result["index_pending"] == []
    response = client.get(
        "/v1/search",
        headers=b0.headers,
        params={"q": "running", "book_id": book["id"]},
    )
    assert response.status_code == 404
    # The same bytes in beta are indexed and searchable for beta only.
    mine = search_upload(client, b0, search_epub())
    sweep(client, db_engine)
    hits = query(client, b0)["hits"]
    assert hits and {hit["book_id"] for hit in hits} == {mine["id"]}
    assert {hit["book_id"] for hit in query(client, a0)["hits"]} == {book["id"]}


def test_own_change_feed_is_tenant_scoped(client, tenants, epub_factory):
    a0, b0 = tenants.a0, tenants.b0
    beta_start = pull(client, b0)
    book = upload(client, a0, epub_factory, "Alpha only")
    applied(push(client, a0, operation(book), annotation_op(book)))

    for page in (pull(client, b0), pull(client, b0, cursor=beta_start["cursor"])):
        assert all(
            change.get("data", {}).get("book_id") != book["id"]
            and change["id"] != book["id"]
            for change in page["changes"]
        ), page
    alpha = pull(client, a0)
    response = client.get(
        "/v1/sync/changes", headers=b0.headers, params={"cursor": alpha["cursor"]}
    )
    assert response.status_code == 410
    assert response.json()["reason"] == "tenant_changed"


def test_idempotency_replay_after_team_remove_is_gone(
    client, db_engine, tenants, epub_factory
):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Household")
    note = annotation_op(book, note="before leaving")
    applied(push(client, a1, note))
    with Session(db_engine) as session:
        device = Device(user_id=a1.user_id, name="a1 tablet", platform="ios")
        session.add(device)
        session.flush()
        secret, _ = mint_token(session, user_id=a1.user_id, device_id=device.id)
        session.commit()
    tablet = SimpleNamespace(headers={"Authorization": f"Bearer {secret}"})
    applied(push(client, a1, operation(book, progress=0.2)))
    epoch = pull(client, a1)["epoch"]
    applied(push(client, tablet, operation(book, base=3, progress=0.3), epoch=epoch))
    # A stale position write conflicts and stores a payload-bearing result.
    stale = operation(book, progress=0.9)
    first = push(client, a1, stale).json()["results"][0]
    assert first["status"] == "conflict"
    assert first["entity"]["data"]["locator"]["locations"]["totalProgression"] == 0.3
    replay = push(client, a1, stale).json()["results"][0]
    assert replay == {**first, "replayed": True}

    with Session(db_engine) as session:
        remove_member(session, session.get(Tenant, tenants.alpha), a1.user_id)
        session.commit()

    # After the move the stored payload is never replayed.
    replay = push(client, a1, stale).json()["results"][0]
    assert replay == {"op_id": stale["op_id"], "status": "gone", "replayed": True}
    replay = push(client, a1, note).json()["results"][0]
    assert replay["replayed"] is True
    assert "entity" not in replay and "conflicts" not in replay
    assert client.get("/v1/books", headers=a1.headers).json()["items"] == []
    assert client.get(f"/v1/books/{book['id']}", headers=a1.headers).status_code == (
        404
    )
    # The leaver's old annotation is tombstoned, and a0 keeps the book.
    assert client.get(f"/v1/books/{book['id']}", headers=a0.headers).status_code == (
        200
    )


# --- /me and /team ----------------------------------------------------------


def test_me_and_patch_share_with_team(client, db_engine, tenants):
    a0 = tenants.a0
    me = client.get("/v1/me", headers=a0.headers).json()
    assert me["tenant_id"] == str(tenants.alpha)
    assert me["share_with_team"] is True

    for body in ({"share_with_team": "no"}, {"share_with_team": None}):
        response = client.patch("/v1/me", headers=a0.headers, json=body)
        assert response.status_code == 422, body
        assert response.json()["code"] == "validation_failed"
    response = client.patch("/v1/me", headers=a0.headers, json={"username": "x"})
    assert response.status_code == 422
    assert response.json()["code"] == "unknown_field"

    off = client.patch("/v1/me", headers=a0.headers, json={"share_with_team": False})
    assert off.status_code == 200
    assert off.json()["share_with_team"] is False
    with Session(db_engine) as session:
        marker = session.get(TeamVisibilityTombstone, (tenants.alpha, a0.user_id))
        assert marker is not None
        reseed = session.get(Tenant, tenants.alpha).team_reseed_epoch
    on = client.patch("/v1/me", headers=a0.headers, json={"share_with_team": True})
    assert on.json()["share_with_team"] is True
    with Session(db_engine) as session:
        assert session.get(TeamVisibilityTombstone, (tenants.alpha, a0.user_id)) is None
        assert session.get(Tenant, tenants.alpha).team_reseed_epoch == reseed + 1


def test_patch_me_requires_write_scope(client, db_engine, tenants):
    with Session(db_engine) as session:
        secret, _ = mint_token(
            session,
            user_id=tenants.a0.user_id,
            device_id=tenants.a0.device_id,
            kind="api",
            scopes=["read"],
        )
        session.commit()
    response = client.patch(
        "/v1/me",
        headers={"Authorization": f"Bearer {secret}"},
        json={"share_with_team": False},
    )
    assert response.status_code == 403


def test_team_roster_lists_only_active_tenant_members(client, db_engine, tenants):
    team = client.get("/v1/team", headers=tenants.a1.headers).json()
    assert team["tenant_id"] == str(tenants.alpha)
    assert team["name"] == "alpha"
    assert [(m["username"], m["initial"], m["current"]) for m in team["members"]] == [
        ("a0", "A", False),
        ("a1", "A", True),
    ]
    assert all(0 <= m["color_slot"] < 8 for m in team["members"])
    beta = client.get("/v1/team", headers=tenants.b0.headers).json()
    assert [m["username"] for m in beta["members"]] == ["b0"]

    assert main_disable(db_engine, "a0")
    team = client.get("/v1/team", headers=tenants.a1.headers).json()
    assert [m["username"] for m in team["members"]] == ["a1"]


def main_disable(db_engine, name):
    from booksync.tenants import set_disabled

    with Session(db_engine) as session:
        user = session.scalar(select(User).where(User.username == name))
        set_disabled(session, user.id, True)
        session.commit()
    return True


# --- Teammate REST reads ----------------------------------------------------


def test_team_positions_and_annotations(client, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Shared")
    applied(push(client, a0, operation(book, progress=0.4)))
    applied(push(client, a1, operation(book, progress=0.6)))
    notes = [
        {
            **annotation_op(book),
            "fields": {**annotation(book), "kind": "note", "note": f"n{index}"},
        }
        for index in range(3)
    ]
    applied(push(client, a0, *notes))
    applied(
        push(
            client,
            a0,
            {**annotation_op(book), "fields": {**annotation(book), "kind": "bookmark"}},
        )
    )
    applied(push(client, a1, annotation_op(book, note="a1 own")))

    positions = client.get(
        f"/v1/books/{book['id']}/team/positions", headers=a1.headers
    ).json()
    assert [row["user_id"] for row in positions["positions"]] == [str(a0.user_id)]
    assert positions["positions"][0]["total_progression"] == 0.4
    assert "device_id" not in positions["positions"][0]

    seen, token = [], None
    while True:
        params = {"limit": 2, "kind": "note"}
        if token:
            params["page_token"] = token
        page = client.get(
            f"/v1/books/{book['id']}/team/annotations",
            headers=a1.headers,
            params=params,
        ).json()
        seen += page["annotations"]
        token = page["next_page_token"]
        if not token:
            break
    assert sorted(row["id"] for row in seen) == sorted(note["id"] for note in notes)
    assert all(row["user_id"] == str(a0.user_id) for row in seen)
    assert all(
        "client_data" not in row and "created_device_id" not in row for row in seen
    )
    everything = client.get(
        f"/v1/books/{book['id']}/team/annotations", headers=a1.headers
    ).json()["annotations"]
    assert len(everything) == 4
    # A token minted for one filter set cannot be reused with another.
    first = client.get(
        f"/v1/books/{book['id']}/team/annotations",
        headers=a1.headers,
        params={"limit": 1},
    ).json()
    response = client.get(
        f"/v1/books/{book['id']}/team/annotations",
        headers=a1.headers,
        params={"limit": 1, "kind": "note", "page_token": first["next_page_token"]},
    )
    assert response.status_code == 400

    # Sharing off hides a0 at once.
    client.patch("/v1/me", headers=a0.headers, json={"share_with_team": False})
    assert (
        client.get(f"/v1/books/{book['id']}/team/positions", headers=a1.headers).json()[
            "positions"
        ]
        == []
    )
    assert (
        client.get(
            f"/v1/books/{book['id']}/team/annotations", headers=a1.headers
        ).json()["annotations"]
        == []
    )
    # a0 still sees a1 (a1 shares).
    assert [
        row["user_id"]
        for row in client.get(
            f"/v1/books/{book['id']}/team/positions", headers=a0.headers
        ).json()["positions"]
    ] == [str(a1.user_id)]


# --- Teammate feed ----------------------------------------------------------


def test_team_feed_snapshot_increments_and_visibility(
    client, db_engine, tenants, epub_factory
):
    a0, a1, b0 = tenants.a0, tenants.a1, tenants.b0
    book = upload(client, a0, epub_factory, "Shared")
    applied(push(client, a0, operation(book)))
    notes = [annotation_op(book, note=f"n{index}") for index in range(3)]
    applied(push(client, a0, *notes))
    applied(push(client, a1, annotation_op(book, note="mine")))
    # Beta's activity never shows up in alpha's team feed.
    beta_book = upload(client, b0, epub_factory, "Beta")
    applied(push(client, b0, operation(beta_book), annotation_op(beta_book)))

    first = team_feed(client, a1, limit=2)
    assert first["has_more"] is True
    assert cursor_kind(first["cursor"]) == "ts"
    rest, cursor = team_drain(client, a1, first["cursor"])
    snapshot = first["changes"] + rest
    assert cursor_kind(cursor) == "ti"
    assert {(c["type"], c["id"]) for c in snapshot} == {
        ("team_position", book["id"]),
        *(("team_annotation", note["id"]) for note in notes),
    }
    assert all(c["user_id"] == str(a0.user_id) for c in snapshot)
    assert not any(c["deleted"] for c in snapshot)
    assert "client_data" not in snapshot[-1]["data"]
    assert team_feed(client, b0)["changes"] == []

    # Incremental: an update, a delete and a beta write.
    delete = {
        "op_id": str(uuid4()),
        "type": "annotation",
        "action": "delete",
        "id": notes[0]["id"],
        "base_rev": 0,
    }
    push(client, a0, delete)
    applied(push(client, b0, annotation_op(beta_book)))
    changes, cursor = team_drain(client, a1, cursor)
    assert [(c["type"], c["id"], c["deleted"]) for c in changes] == [
        ("team_annotation", notes[0]["id"], True)
    ]
    assert changes[0]["data"] == {"book_id": book["id"], "user_id": str(a0.user_id)}

    # Sharing off: a team_member marker evicts a0's rows.
    client.patch("/v1/me", headers=a0.headers, json={"share_with_team": False})
    changes, cursor = team_drain(client, a1, cursor)
    assert changes == [
        {
            "type": "team_member",
            "id": str(a0.user_id),
            "user_id": str(a0.user_id),
            "rev": changes[0]["rev"],
            "deleted": True,
            "data": {"user_id": str(a0.user_id)},
        }
    ]
    # Writes while hidden never reach the team feed.
    applied(push(client, a0, annotation_op(book)))
    assert team_drain(client, a1, cursor)[0] == []

    # Sharing back on reseeds: the old cursor is 410 team_changed.
    client.patch("/v1/me", headers=a0.headers, json={"share_with_team": True})
    gone = team_feed(client, a1, status=410, cursor=cursor)
    assert gone["reason"] == "team_changed"
    resnap, _ = team_drain(client, a1)
    assert len([c for c in resnap if c["type"] == "team_annotation"]) == 3


def test_team_feed_rejects_own_cursors_and_bad_limits(client, tenants):
    a0 = tenants.a0
    own = pull(client, a0)["cursor"]
    assert team_feed(client, a0, status=400, cursor=own)["code"] == "bad_request"
    team = team_feed(client, a0)["cursor"]
    response = client.get(
        "/v1/sync/changes", headers=a0.headers, params={"cursor": team}
    )
    assert response.status_code == 400
    assert team_feed(client, a0, status=422, limit=0)
    assert team_feed(client, a0, status=422, limit=100000)


def test_team_cursor_from_another_tenant_is_team_changed(client, tenants):
    alpha = team_feed(client, tenants.a0)["cursor"]
    gone = team_feed(client, tenants.b0, status=410, cursor=alpha)
    assert gone["reason"] == "team_changed"


def test_team_remove_evicts_leaver_both_ways(client, db_engine, tenants, epub_factory):
    a0, a1 = tenants.a0, tenants.a1
    book = upload(client, a0, epub_factory, "Household")
    applied(push(client, a0, operation(book)))
    applied(push(client, a1, operation(book), annotation_op(book)))
    _, a0_cursor = team_drain(client, a0)
    a1_own = pull(client, a1)

    with Session(db_engine) as session:
        remove_member(session, session.get(Tenant, tenants.alpha), a1.user_id)
        session.commit()

    # a0's team feed carries a team_member marker for the leaver.
    changes, _ = team_drain(client, a0, a0_cursor)
    assert [(c["type"], c["id"]) for c in changes] == [("team_member", str(a1.user_id))]
    # The leaver's old cursors are stale in their new tenant.
    response = client.get(
        "/v1/sync/changes", headers=a1.headers, params={"cursor": a1_own["cursor"]}
    )
    assert response.status_code == 410
    assert response.json()["reason"] == "tenant_changed"
    assert (
        client.get("/v1/team", headers=a1.headers).json()["members"][0]["username"]
        == "a1"
    )
    with Session(db_engine) as session:
        live = session.scalar(
            select(func.count())
            .select_from(Position)
            .where(Position.user_id == a1.user_id, Position.deleted_at.is_(None))
        )
        assert live == 0


def test_prune_drops_old_visibility_tombstones(client, db_engine, tenants):
    client.patch("/v1/me", headers=tenants.a0.headers, json={"share_with_team": False})
    with Session(db_engine) as session:
        session.execute(
            text(
                "UPDATE team_visibility_tombstones "
                "SET updated_at = now() - interval '181 days'"
            )
        )
        session.commit()
        result = prune(session, client.app.state.settings)
        assert result["team_visibility_tombstones"] == 1
        assert session.scalar(select(func.count(TeamVisibilityTombstone.rev))) == 0


# --- CLI --------------------------------------------------------------------


def test_cli_tenants_and_teams(db_engine, cli_database, monkeypatch, capsys):
    def add_user(*args):
        monkeypatch.setattr("sys.stdin", io.StringIO("password\n"))
        return main(["user", "add", *args, "--password-stdin"])

    assert main(["tenant", "add", "Household"]) == 0
    assert main(["tenant", "add", "household"]) == 1
    assert add_user("eli", "--tenant", "HOUSEHOLD") == 0
    assert add_user("sam", "--tenant", "missing") == 1
    assert "Tenant not found." in capsys.readouterr().err
    assert add_user("sam") == 0
    assert add_user("kim") == 0
    with Session(db_engine) as session:
        users = {u.username: u for u in session.scalars(select(User))}
        household = session.scalar(select(Tenant).where(Tenant.name == "Household"))
        assert users["eli"].tenant_id == household.id
        assert len({u.tenant_id for u in users.values()}) == 3
        start_reseed = household.team_reseed_epoch
        sam_solo = users["sam"].tenant_id

    assert main(["team", "add", "household", "sam"]) == 0
    assert main(["team", "add", "household", "sam"]) == 1
    with Session(db_engine) as session:
        sam = session.scalar(select(User).where(User.username == "sam"))
        assert sam.tenant_id == household.id
        assert session.get(Tenant, household.id).team_reseed_epoch == start_reseed + 1
        kim_tenant = session.scalar(
            select(User.tenant_id).where(User.username == "kim")
        )
    assert sam_solo != household.id

    assert main(["team", "remove", "household", "sam"]) == 0
    assert main(["team", "remove", "household", "sam"]) == 1
    with Session(db_engine) as session:
        sam = session.scalar(select(User).where(User.username == "sam"))
        assert sam.tenant_id not in {household.id, sam_solo}
        marker = session.get(TeamVisibilityTombstone, (household.id, sam.id))
        assert marker is not None
    # The sole member cannot be removed.
    assert main(["team", "remove", str(kim_tenant), "kim"]) == 1
    assert main(["user", "disable", "eli"]) == 0
    with Session(db_engine) as session:
        eli = session.scalar(select(User).where(User.username == "eli"))
        assert session.get(TeamVisibilityTombstone, (household.id, eli.id))


def test_cli_team_add_rejects_tenant_with_books(
    client, db_engine, cli_database, tenants, epub_factory, capsys
):
    upload(client, tenants.b0, epub_factory, "Beta library")
    assert main(["team", "add", "alpha", "b0"]) == 1
    assert "libraries are never merged" in capsys.readouterr().err
    with Session(db_engine) as session:
        assert session.get(User, tenants.b0.user_id).tenant_id == tenants.beta


# --- Migration --------------------------------------------------------------


def alembic_config(db_engine):
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    return config


def test_migration_backfills_household_and_guards_downgrade(db_engine):
    config = alembic_config(db_engine)
    try:
        command.downgrade(config, "0008_book_text")
        with db_engine.begin() as connection:
            for name in ("eli", "sam"):
                connection.execute(
                    text(
                        "INSERT INTO users (id, username, password_hash) "
                        "VALUES (:id, :name, 'unused')"
                    ),
                    {"id": uuid4(), "name": name},
                )
        command.upgrade(config, "head")
        with db_engine.connect() as connection:
            tenants = connection.execute(text("SELECT id, name FROM tenants")).all()
            assert len(tenants) == 1
            owners = (
                connection.execute(text("SELECT DISTINCT tenant_id FROM users"))
                .scalars()
                .all()
            )
            assert owners == [tenants[0].id]

        # Two tenants owning data: downgrading would merge them, so it refuses.
        with db_engine.begin() as connection:
            other = uuid4()
            connection.execute(
                text("INSERT INTO tenants (id, name) VALUES (:id, 'other')"),
                {"id": other},
            )
            connection.execute(
                text("UPDATE users SET tenant_id = :id WHERE username = 'sam'"),
                {"id": other},
            )
        with pytest.raises(Exception, match="Refusing to downgrade"):
            command.downgrade(config, "0008_book_text")
    finally:
        with db_engine.begin() as connection:
            connection.execute(text("DELETE FROM users"))
        command.upgrade(config, "head")
