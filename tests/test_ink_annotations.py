"""Ink payloads, whole-record conflicts, feeds, and lifecycle integration."""

import copy
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_annotations import edit, send
from test_migrations import ALEMBIC_INI
from test_sync import pull, upload
from test_sync import readers as sync_readers
from test_tenants import team_feed
from test_tenants import tenants as tenant_readers

from booksync.errors import ApiError
from booksync.models import Annotation, SyncState, Tenant
from booksync.sync.edits import annotation_patch, validate_json_size, validate_strokes
from booksync.sync.entities import ANNOTATION_FIELDS
from booksync.sync.operations import Operation
from booksync.sync.prune import prune
from booksync.sync.rules import merge_fields
from booksync.tenants import remove_member, set_disabled

readers = sync_readers
tenants = tenant_readers
INK_FIELDS = ("strokes", "opacity", "width", "layout")


def ink(**overrides):
    return {
        "kind": "ink",
        "locator": {
            "href": "OEBPS/chapter.xhtml",
            "locations": {"progression": 0.2},
        },
        "color": "yellow",
        "strokes": [[0, 0, 10000, 10000], [1200, 3400]],
        "width": 0.03,
        "layout": {
            "aspect_ratio": 0.65,
            "font_size": 18,
            "layout_id": "readium-epub-paginated-v1",
        },
        **overrides,
    }


def patch(fields, row=None):
    return annotation_patch(
        Operation(
            op_id=uuid4(), type="annotation", action="upsert", base_rev=0, fields=fields
        ),
        row,
    )


INVALID_PAYLOADS = (
    [
        ({"strokes": value}, "validation_failed")
        for value in (
            [],
            [[]],
            [[1]],
            [[1, 2, 3]],
            [[-1, 0]],
            [[0, 10001]],
            [[1.0, 0]],
            [[True, 0]],
            ["bad"],
            None,
            "bad",
            [[0, 0]] * 4001,
            [[0, 0]] * 10000,
        )
    ]
    + [
        ({field: value}, "validation_failed")
        for field, values in (
            ("opacity", (0, -0.1, 1.01, True, "0.35", None)),
            ("width", (0, -0.1, 0.251, False, "0.03", None)),
            ("color", ("", "x" * 33, None)),
            ("style", (None, "underline")),
            ("note", (None, "text")),
            ("title", (None, "text")),
            ("layout", (None, {}, "bad")),
        )
        for value in values
    ]
    + [
        ({"layout": {**ink()["layout"], key: value}}, code)
        for key, value, code in (
            ("aspect_ratio", 0.1, "validation_failed"),
            ("aspect_ratio", 10, "validation_failed"),
            ("aspect_ratio", True, "validation_failed"),
            ("font_size", 0, "validation_failed"),
            ("font_size", 1001, "validation_failed"),
            ("font_size", False, "validation_failed"),
            ("layout_id", "", "validation_failed"),
            ("layout_id", "x" * 129, "validation_failed"),
            ("layout_id", 1, "validation_failed"),
            ("extra", 1, "unknown_field"),
        )
    ]
    + [
        ({"locator": value}, "invalid_locator")
        for value in [
            {"href": "chapter.xhtml"},
            {"href": "chapter.xhtml", "locations": {}},
            None,
            {"locations": {"progression": 0.2}},
            *[
                {"href": "chapter.xhtml", "locations": {"progression": n}}
                for n in (-0.1, 1.1, True, "0.2", None)
            ],
            {"href": "chapter.xhtml", "locations": {"progression": 0, "position": 0}},
            {
                "href": "chapter.xhtml",
                "locations": {"progression": 0, "position": True},
            },
            {
                "href": "chapter.xhtml",
                "locations": {"progression": 0, "totalProgression": 2},
            },
        ]
    ]
)


@pytest.mark.parametrize("fields,code", INVALID_PAYLOADS)
def test_ink_invalid_payloads_rest_and_push(
    client, readers, epub_factory, fields, code
):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    body = ink(**fields)
    response = client.post(
        f"/v1/books/{book['id']}/annotations", headers=reader.headers, json=body
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == code
    result = send(client, reader, edit(book, body))
    assert result["status"] == "rejected"
    assert result["error"]["code"] == code
    assert pull(client, reader)["head_rev"] == book["rev"]


@pytest.mark.parametrize("field", ("locator", "color", "strokes", "width", "layout"))
def test_ink_required_on_create(field):
    body = ink()
    del body[field]
    with pytest.raises(ApiError):
        patch(body)


@pytest.mark.parametrize("field", ("opacity", "width"))
@pytest.mark.parametrize("value", (float("nan"), float("inf"), -float("inf")))
def test_ink_nonfinite_numbers_rejected(field, value):
    with pytest.raises(ApiError):
        patch(ink(**{field: value}))


@pytest.mark.parametrize("field", ("aspect_ratio", "font_size"))
@pytest.mark.parametrize("value", (float("nan"), float("inf"), -float("inf")))
def test_ink_nonfinite_layout_rejected(field, value):
    with pytest.raises(ApiError):
        patch(ink(layout={**ink()["layout"], field: value}))


def test_ink_compact_json_byte_cap():
    # Exercise the defensive byte cap independently of shape/point validation.
    validate_json_size("x" * 65534, 65536)
    with pytest.raises(ApiError):
        validate_json_size("x" * 65535, 65536)
    with pytest.raises(ApiError):
        validate_json_size("é" * 32768, 65536)
    strokes = [[10000, 10000]] * 4000
    assert len(json.dumps(strokes, separators=(",", ":")).encode()) == 56001
    validate_strokes(strokes)
    with pytest.raises(ApiError):
        validate_strokes(strokes + [[0, 0]])
    with pytest.raises(ApiError):
        validate_strokes(["x" * 65536])


@pytest.mark.parametrize("kind", ("highlight", "note", "bookmark"))
@pytest.mark.parametrize("field", INK_FIELDS)
def test_other_kinds_reject_ink_fields(kind, field):
    fields = {
        "kind": kind,
        "locator": {"href": "chapter.xhtml", "text": {"highlight": "text"}},
    }
    if kind == "note":
        fields["note"] = "text"
    for value in (ink(opacity=0.35)[field], None):
        with pytest.raises(ApiError):
            patch({**fields, field: value})


def test_ink_roundtrip_order_export_and_eraser(
    client, db_engine, readers, epub_factory
):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    body = ink(
        file_sha256=book["file"]["sha256"].upper(),
        client_data={"opaque": [True, "é", None]},
        client_created_at="2026-12-06T01:02:03Z",
    )
    op = edit(book, body)
    initial = send(client, phone, op)
    change = next(
        c for c in pull(client, tablet)["changes"] if c["type"] == "annotation"
    )
    assert change["id"] == op["id"]
    assert change["rev"] == initial["rev"]
    assert change["data"]["opacity"] == 0.35
    for key, value in body.items():
        if key != "file_sha256":
            assert change["data"][key] == value
    assert change["data"]["file_sha256"] == book["file"]["sha256"]
    path = f"/v1/annotations/{op['id']}"
    original = client.get(path, headers=phone.headers).json()
    assert original == {"id": op["id"], "rev": initial["rev"], **change["data"]}
    with Session(db_engine) as session:
        row = session.get(Annotation, (phone.user_id, UUID(op["id"])))
        assert row.total_progression is None
        assert row.field_meta == {
            key: {"rev": row.rev, "device": str(phone.device_id)}
            for key in (*body, "opacity")
        }
    created = []
    for progression in (0.8, 0.1):
        fields = ink(
            opacity=1,
            width=0.25,
            locator={
                "href": "chapter.xhtml",
                "locations": {
                    "progression": progression,
                    "totalProgression": progression,
                    "position": 1,
                },
            },
        )
        response = client.post(
            f"/v1/books/{book['id']}/annotations", headers=phone.headers, json=fields
        )
        assert response.status_code == 201, response.text
        assert response.json()["opacity"] == 1
        created.append(response.json()["id"])
    listing = f"/v1/books/{book['id']}/annotations"
    items = client.get(listing + "?kind=ink", headers=phone.headers).json()["items"]
    assert [row["id"] for row in items] == [created[1], created[0], op["id"]]
    assert (
        len(client.get("/v1/annotations", headers=tablet.headers).json()["items"]) == 3
    )
    markdown = client.get(listing + "?format=markdown", headers=phone.headers)
    assert markdown.status_code == 200
    assert "yellow, 2 stroke(s)" in markdown.text
    assert "Location: OEBPS/chapter.xhtml" in markdown.text
    erased = client.patch(path, headers=tablet.headers, json={"strokes": [[0, 10000]]})
    assert erased.status_code == 200, erased.text
    assert erased.json()["strokes"] == [[0, 10000]]
    for fields, code in (
        ({"kind": "highlight"}, "immutable_field"),
        ({"book_id": str(uuid4())}, "immutable_field"),
        ({"client_created_at": "2026-12-06T02:00:00Z"}, "immutable_field"),
        ({"locator": {"href": "chapter.xhtml"}}, "invalid_locator"),
        ({"strokes": []}, "validation_failed"),
    ):
        result = client.patch(path, headers=phone.headers, json=fields)
        assert result.status_code == 422 and result.json()["code"] == code
        rejected = send(client, phone, edit(book, fields, id=op["id"]))
        assert rejected["status"] == "rejected" and rejected["error"]["code"] == code
        assert client.get(path, headers=phone.headers).json() == erased.json()
    assert client.delete(path, headers=phone.headers).status_code == 204
    assert client.get(path, headers=tablet.headers).status_code == 404


def test_ink_atomic_conflicts_rest_and_push(client, db_engine, readers, epub_factory):
    phone, tablet = readers[:2]
    book = upload(client, phone, epub_factory)
    op = edit(book, ink())
    initial = send(client, phone, op)
    baseline = initial["rev"]
    epoch = pull(client, phone)["epoch"]
    updated = send(
        client,
        phone,
        edit(book, {"strokes": [[5, 6]]}, id=op["id"], base=baseline),
        epoch,
    )
    path = f"/v1/annotations/{op['id']}"
    stored = client.get(path, headers=phone.headers).json()
    with Session(db_engine) as session:
        metadata = copy.deepcopy(
            session.get(Annotation, (phone.user_id, UUID(op["id"]))).field_meta
        )
    for fields in (
        {"color": "green"},
        {"color": "green", "opacity": 0.35},
        {"strokes": [[7, 8]], "color": "green", "opacity": 0.35},
    ):
        result = send(
            client, tablet, edit(book, fields, id=op["id"], base=baseline), epoch
        )
        assert result["status"] == "conflict" and result["rev"] == updated["rev"]
        assert {c["field"] for c in result["conflicts"]} == set(fields) - {"opacity"}
        assert result["entity"]["data"] == {
            k: v for k, v in stored.items() if k not in {"id", "rev"}
        }
        failed = client.patch(
            path, headers={**tablet.headers, "If-Match": f'"{baseline}"'}, json=fields
        )
        assert (
            failed.status_code == 409 and failed.json()["code"] == "precondition_failed"
        )
        assert failed.json()["entity"] == stored
        assert client.get(path, headers=phone.headers).json() == stored
        assert pull(client, phone)["head_rev"] == updated["rev"]
    # A concurrent all-equal update is a no-op, including its provenance.
    equal = send(
        client, tablet, edit(book, {"opacity": 0.35}, id=op["id"], base=baseline), epoch
    )
    assert equal["status"] == "applied" and equal["rev"] == updated["rev"]
    with Session(db_engine) as session:
        assert (
            session.get(Annotation, (phone.user_id, UUID(op["id"]))).field_meta
            == metadata
        )
    same_device = client.patch(
        path,
        headers={**phone.headers, "If-Match": f'"{baseline}"'},
        json={"color": "pink", "width": 0.04},
    )
    assert same_device.status_code == 200, same_device.text
    assert same_device.json()["color"] == "pink"
    with Session(db_engine) as session:
        row = session.get(Annotation, (phone.user_id, UUID(op["id"])))
        assert all(
            row.field_meta[k] == {"rev": row.rev, "device": str(phone.device_id)}
            for k in ("color", "width")
        )
    lww = client.patch(
        path, headers=tablet.headers, json={"color": "blue", "strokes": [[9, 10]]}
    )
    assert lww.status_code == 200 and lww.json()["color"] == "blue"
    deleted = send(
        client,
        phone,
        edit(book, {}, id=op["id"], action="delete", base=baseline),
        epoch,
    )
    assert deleted["status"] == "applied" and deleted["rev"] > lww.json()["rev"]
    assert (
        send(client, tablet, edit(book, {"color": "green"}, id=op["id"]))["status"]
        == "gone"
    )


def test_ink_atomic_rule_checks_all_provenance():
    device = uuid4()
    # Provenance outside the supplied fields still prevents a disjoint edit.
    accepted, conflicts, status = merge_fields(
        {"color": "yellow", "opacity": 0.35},
        {"color": "green", "opacity": 0.35},
        {"strokes": {"rev": 3, "device": str(uuid4())}},
        2,
        device,
        atomic=True,
    )
    assert accepted == {} and status == "conflict"
    assert conflicts == [{"field": "color", "server": "yellow", "yours": "green"}]


@pytest.mark.parametrize("mode", ("push_delete", "rest_delete", "purge", "leave"))
def test_ink_tombstones_and_pruning(client, db_engine, readers, epub_factory, mode):
    owner, _, teammate, _ = readers
    book = upload(client, owner, epub_factory)
    op = edit(book, ink(client_data={"secret": "private"}))
    send(client, owner, op)
    team_cursor = team_feed(client, teammate)["cursor"]
    if mode == "push_delete":
        send(client, owner, edit(book, {}, id=op["id"], action="delete"))
    elif mode == "rest_delete":
        assert (
            client.delete(
                f"/v1/annotations/{op['id']}", headers=owner.headers
            ).status_code
            == 204
        )
    elif mode == "purge":
        assert (
            client.delete(
                f"/v1/books/{book['id']}?purge=true", headers=owner.headers
            ).status_code
            == 204
        )
    else:
        with Session(db_engine) as session:
            remove_member(session, session.get(Tenant, owner.tenant_id), owner.user_id)
            session.commit()
    deleted = next(
        c for c in pull(client, owner)["changes"] if c["type"] == "annotation"
    )
    assert deleted["deleted"] and deleted["data"] == {"book_id": book["id"]}
    team_changes = team_feed(client, teammate, cursor=team_cursor)["changes"]
    if mode == "leave":
        assert [(c["type"], c["deleted"]) for c in team_changes] == [
            ("team_member", True)
        ]
    else:
        assert team_changes == [
            {
                "type": "team_annotation",
                "id": op["id"],
                "user_id": str(owner.user_id),
                "rev": deleted["rev"],
                "deleted": True,
                "data": {"book_id": book["id"], "user_id": str(owner.user_id)},
            }
        ]
    with Session(db_engine) as session:
        row = session.get(Annotation, (owner.user_id, UUID(op["id"])))
        assert all(
            getattr(row, key) is None
            for key in (*ANNOTATION_FIELDS, "total_progression", "created_device_id")
        )
        # JSONB tombstone payloads must be SQL NULL, not JSON null.
        assert session.execute(
            text("SELECT strokes IS NULL, layout IS NULL FROM annotations")
        ).one() == (True, True)
        assert row.field_meta == {}
        row.deleted_at = datetime.now(UTC) - timedelta(days=181)
        session.commit()
        assert prune(session, client.app.state.settings)["annotations"] == 1
        assert session.get(Annotation, (owner.user_id, UUID(op["id"]))) is None
        assert session.get(SyncState, 1).min_valid_rev >= deleted["rev"]


@pytest.mark.parametrize("visibility", ("share_off", "disabled"))
def test_ink_team_visibility_and_tenant_isolation(
    client, db_engine, tenants, epub_factory, visibility
):
    owner, teammate, outsider = tenants.a0, tenants.a1, tenants.b0
    book = upload(client, owner, epub_factory)
    op = edit(book, ink(client_data={"secret": True}))
    send(client, owner, op)
    path = f"/v1/books/{book['id']}/team/annotations?kind=ink"
    response = client.get(path, headers=teammate.headers)
    assert response.status_code == 200, response.text
    data = response.json()["annotations"][0]
    assert data["id"] == op["id"] and data["kind"] == "ink"
    assert "created_device_id" not in data and "client_data" not in data
    assert all(data[key] == ink(opacity=0.35)[key] for key in INK_FIELDS)
    feed = team_feed(client, teammate)
    assert len(feed["changes"]) == 1
    change = feed["changes"][0]
    assert change["type"] == "team_annotation" and change["id"] == op["id"]
    assert change["data"] == {k: v for k, v in data.items() if k != "id"}
    assert not any(c["type"] == "annotation" for c in pull(client, teammate)["changes"])
    assert team_feed(client, outsider)["changes"] == []
    assert client.get(path, headers=outsider.headers).status_code == 404
    for reader in (teammate, outsider):
        for method in (client.get, client.patch, client.delete):
            kwargs = {"json": {"color": "green"}} if method == client.patch else {}
            assert (
                method(
                    f"/v1/annotations/{op['id']}", headers=reader.headers, **kwargs
                ).status_code
                == 404
            )
        result = send(
            client,
            reader,
            edit(book, {"color": "green"}, id=op["id"], base=1),
            pull(client, reader)["epoch"],
        )
        assert result["status"] == "gone"
    if visibility == "share_off":
        assert (
            client.patch(
                "/v1/me", headers=owner.headers, json={"share_with_team": False}
            ).status_code
            == 200
        )
    else:
        with Session(db_engine) as session:
            set_disabled(session, owner.user_id, True)
            session.commit()
    assert client.get(path, headers=teammate.headers).json()["annotations"] == []
    assert team_feed(client, teammate)["changes"] == []
    eviction = team_feed(client, teammate, cursor=feed["cursor"])["changes"]
    assert len(eviction) == 1 and eviction[0]["type"] == "team_member"
    assert eviction[0]["deleted"] and eviction[0]["user_id"] == str(owner.user_id)


def test_ink_migration_upgrade_downgrade_refusal(
    client, db_engine, readers, epub_factory
):
    config = Config(str(ALEMBIC_INI))
    config.set_main_option(
        "sqlalchemy.url",
        db_engine.url.render_as_string(hide_password=False).replace("%", "%%"),
    )
    owner = readers[0]
    book = upload(client, owner, epub_factory)
    # Existing annotations survive upgrade and the safe downgrade intact.
    bookmark = edit(book, {"kind": "bookmark", "locator": {"href": "chapter.xhtml"}})
    send(client, owner, bookmark)
    command.downgrade(config, "0010_original_files")
    try:
        with db_engine.begin() as connection:
            assert not set(INK_FIELDS) & {
                c["name"] for c in inspect(connection).get_columns("annotations")
            }
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.execute(text("UPDATE annotations SET kind = 'ink'"))
        command.upgrade(config, "head")
        op = edit(book, ink())
        send(client, owner, op)
        with pytest.raises(
            DBAPIError, match="Delete ink annotations before downgrading"
        ):
            command.downgrade(config, "0010_original_files")
        with db_engine.connect() as connection:
            assert (
                MigrationContext.configure(connection).get_current_revision()
                == ScriptDirectory.from_config(config).get_current_head()
            )
            assert set(INK_FIELDS) <= {
                c["name"] for c in inspect(connection).get_columns("annotations")
            }
        assert (
            client.delete(
                f"/v1/annotations/{op['id']}", headers=owner.headers
            ).status_code
            == 204
        )
        command.downgrade(config, "0010_original_files")
        with db_engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT kind FROM annotations WHERE id = :id"),
                    {"id": UUID(bookmark["id"])},
                ).scalar_one()
                == "bookmark"
            )
    finally:
        command.upgrade(config, "head")


def test_ink_maximum_strokes_roundtrip(client, readers, epub_factory):
    owner = readers[0]
    book = upload(client, owner, epub_factory)
    strokes = [[10000, 10000]] * 4000
    response = client.post(
        f"/v1/books/{book['id']}/annotations",
        headers=owner.headers,
        json=ink(strokes=strokes),
    )
    assert response.status_code == 201, response.text
    assert response.json()["strokes"] == strokes
    result = send(client, owner, edit(book, ink(strokes=strokes, opacity=0.7)))
    assert result["status"] == "applied"
    rows = [c for c in pull(client, owner)["changes"] if c["type"] == "annotation"]
    assert len(rows) == 2 and all(c["data"]["strokes"] == strokes for c in rows)


@pytest.mark.parametrize("bad", (float("nan"), float("inf"), 1e999))
def test_ink_shape_is_checked_before_size(bad):
    # json.dumps(allow_nan=False) would raise ValueError (a 500) on these if
    # the size check ran before the shape check.
    with pytest.raises(ApiError):
        validate_strokes([[bad, 0]])
    with pytest.raises(ApiError):
        patch(ink(strokes=[[bad, 0]]))
    with pytest.raises(ApiError):
        patch(ink(layout={**ink()["layout"], "layout_id": bad}))
    with pytest.raises(ApiError):
        patch(ink(layout={**ink()["layout"], "aspect_ratio": bad}))


def test_ink_explicit_null_opacity_is_rejected_on_create():
    # Documented in §10: omitted opacity defaults to 0.35, explicit null is invalid.
    with pytest.raises(ApiError):
        patch(ink(opacity=None))
    assert patch(ink())["opacity"] == 0.35


def test_ink_explicit_null_opacity_is_rejected_on_update(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    created = client.post(
        f"/v1/books/{book['id']}/annotations",
        headers=reader.headers,
        json=ink(opacity=0.5),
    )
    assert created.status_code == 201, created.text
    path = f"/v1/annotations/{created.json()['id']}"
    before = client.get(path, headers=reader.headers).json()
    assert before["opacity"] == 0.5
    rejected = client.patch(
        path,
        headers={**reader.headers, "If-Match": f'"{before["rev"]}"'},
        json={"opacity": None},
    )
    assert rejected.status_code == 422, rejected.text
    assert client.get(path, headers=reader.headers).json() == before
    # Library-level partial update against the stored row, not row=None.
    with pytest.raises(ApiError):
        patch({"opacity": None}, row=SimpleNamespace(kind="ink"))


def test_ink_markdown_export_escapes_the_colour(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    response = client.post(
        f"/v1/books/{book['id']}/annotations",
        headers=reader.headers,
        json=ink(color="*x*\n# Injected <b>"),
    )
    assert response.status_code == 201, response.text
    text = client.get(
        f"/v1/books/{book['id']}/annotations?format=markdown", headers=reader.headers
    ).text
    assert "Ink: \\*x\\* \\# Injected \\<b\\>, 2 stroke(s)" in text
    assert not any(line.startswith("# Injected") for line in text.splitlines())
