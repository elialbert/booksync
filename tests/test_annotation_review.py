from uuid import UUID

import pytest
from sqlalchemy import inspect
from sqlalchemy.orm import Session
from test_annotations import edit, highlight, send
from test_sync import operation, pull, push, upload
from test_sync import readers as sync_readers

from booksync.models import Annotation

readers = sync_readers


@pytest.mark.parametrize("path", ["/v1/annotations", "/v1/books"])
def test_search_rejects_nul(client, readers, epub_factory, path):
    upload(client, readers[0], epub_factory)
    response = client.get(path, params={"q": "a\x00b"}, headers=readers[0].headers)
    assert response.status_code == 422
    assert response.json()["code"] == "validation_failed"
    assert response.json()["errors"][0]["path"] == "q"


@pytest.mark.parametrize(
    "target",
    [
        "envelope",
        "annotation",
        "book",
        "book_state",
        "position",
        "book_reference",
        "author",
    ],
)
def test_push_unknown_fields_rejected_per_op(client, readers, epub_factory, target):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    if target in {"book", "author"}:
        op = edit(book, {"title": "changed"}, kind="book", action="update")
    elif target == "book_state":
        op = edit(book, {"favorite": True}, kind="book_state", action="update")
    elif target == "position":
        op = operation(book)
    else:
        op = highlight(book)
    if target == "envelope":
        op["typo"] = True
    elif target == "book_reference":
        op.pop("book_id")
        op["book"] = {"sha256": book["file"]["sha256"], "typo": True}
    elif target == "author":
        op["fields"]["authors"] = [{"name": "Author", "typo": True}]
    else:
        op["fields"]["typo"] = True
    good = edit(book, {"description": "valid next op"}, kind="book", action="update")
    results = push(client, reader, op, good).json()["results"]
    assert results[0]["status"] == "rejected"
    assert results[0]["error"]["code"] == "unknown_field"
    assert results[1]["status"] == "applied"
    assert send(client, reader, op)["error"]["code"] == "unknown_field"
    assert (
        client.get(f"/v1/books/{book['id']}", headers=reader.headers).json()["title"]
        == book["title"]
    )


@pytest.mark.parametrize(
    "target", ["book", "annotation_create", "annotation_patch", "author"]
)
def test_rest_unknown_fields_rejected_atomically(client, readers, epub_factory, target):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    book_path = f"/v1/books/{book['id']}"
    if target == "annotation_create":
        response = client.post(
            book_path + "/annotations",
            headers=reader.headers,
            json={**highlight(book)["fields"], "typo": True},
        )
    elif target == "annotation_patch":
        initial = client.post(
            book_path + "/annotations",
            headers=reader.headers,
            json=highlight(book)["fields"],
        ).json()
        path = f"/v1/annotations/{initial['id']}"
        response = client.patch(
            path, headers=reader.headers, json={"color": "green", "typo": True}
        )
        assert client.get(path, headers=reader.headers).json() == initial
    else:
        fields = {"title": "must rollback", "favorite": True, "typo": True}
        if target == "author":
            fields = {
                "title": "must rollback",
                "authors": [{"name": "Author", "typo": True}],
            }
        response = client.patch(book_path, headers=reader.headers, json=fields)
    assert response.status_code == 422
    assert response.json()["code"] == "unknown_field"
    current = client.get(book_path, headers=reader.headers).json()
    assert current["title"] == book["title"] and current["favorite"] is False


@pytest.mark.parametrize("value", [None, "2026-12-05T02:03:04Z"])
def test_client_created_at_immutable(client, readers, epub_factory, value):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = highlight(book)
    assert send(client, reader, op)["status"] == "applied"
    path = f"/v1/annotations/{op['id']}"
    original = client.get(path, headers=reader.headers).json()
    fields = {"color": "green", "client_created_at": value}
    result = send(client, reader, edit(book, fields, id=op["id"]))
    assert (
        result["status"] == "rejected" and result["error"]["code"] == "immutable_field"
    )
    response = client.patch(path, headers=reader.headers, json=fields)
    assert response.status_code == 422 and response.json()["code"] == "immutable_field"
    assert client.get(path, headers=reader.headers).json() == original
    # Repeating the creation timestamp is permitted, like kind/book_id.
    result = send(
        client,
        reader,
        edit(book, {"client_created_at": original["client_created_at"]}, id=op["id"]),
    )
    assert result["status"] == "applied" and result["rev"] == original["rev"]


@pytest.mark.parametrize(
    "field",
    [
        "title",
        "series",
        "language",
        "author_name",
        "author_sort_name",
        "author_role",
        "tag",
        "description",
    ],
)
def test_book_text_bounds(client, readers, epub_factory, field):
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    limit = 65536 if field == "description" else 1024
    if field.startswith("author_") or field == "tag":
        limit = 256

    def fields(value):
        if field.startswith("author_"):
            return {
                "authors": [{"name": "Author", field.removeprefix("author_"): value}]
            }
        if field == "tag":
            return {"tags": [value]}
        return {field: value}

    valid = "é" * (limit // 2) if field == "description" else "x" * limit
    invalid = valid + "é" if field == "description" else valid + "x"
    assert (
        send(client, reader, edit(book, fields(valid), kind="book", action="update"))[
            "status"
        ]
        == "applied"
    )
    result = send(
        client, reader, edit(book, fields(invalid), kind="book", action="update")
    )
    assert result["status"] == "rejected"
    response = client.patch(
        f"/v1/books/{book['id']}", headers=reader.headers, json=fields(invalid)
    )
    assert response.status_code == 422


def test_annotation_title_cap_and_markdown_escaping(client, readers, epub_factory):
    reader = readers[0]
    book = upload(client, reader, epub_factory, "Book\n# injected [link](url)")
    path = f"/v1/books/{book['id']}/annotations"
    fields = {
        "kind": "bookmark",
        "locator": {"href": "chapter.xhtml"},
        "title": "x" * 1025,
    }
    assert client.post(path, headers=reader.headers, json=fields).status_code == 422
    assert send(client, reader, edit(book, fields))["status"] == "rejected"
    fields["title"] = "x" * 1024
    created = client.post(path, headers=reader.headers, json=fields)
    assert created.status_code == 201
    annotation_path = f"/v1/annotations/{created.json()['id']}"
    assert (
        client.patch(
            annotation_path, headers=reader.headers, json={"title": "x" * 1025}
        ).status_code
        == 422
    )
    fields["title"] = "Marker\r\n## injected *bold* [link](url) <b> &entity;"
    assert (
        client.patch(
            annotation_path, headers=reader.headers, json={"title": fields["title"]}
        ).status_code
        == 200
    )
    markdown = client.get(path + "?format=markdown", headers=reader.headers).text
    assert markdown.splitlines()[0] == r"# Book \# injected \[link\]\(url\)"
    assert (
        markdown.splitlines()[2]
        == r"## Marker \#\# injected \*bold\* \[link\]\(url\) \<b\> \&entity\;"
    )
    assert len([line for line in markdown.splitlines() if line.startswith("#")]) == 2


def test_annotation_book_index_and_null_device(
    client, db_engine, readers, epub_factory
):
    assert any(
        index["column_names"] == ["book_id"]
        for index in inspect(db_engine).get_indexes("annotations")
    )
    reader = readers[0]
    book = upload(client, reader, epub_factory)
    op = highlight(book)
    assert send(client, reader, op)["status"] == "applied"
    with Session(db_engine) as session:
        session.get(
            Annotation, (reader.user_id, UUID(op["id"]))
        ).created_device_id = None
        session.commit()
    assert (
        client.get(f"/v1/annotations/{op['id']}", headers=reader.headers).json()[
            "created_device_id"
        ]
        is None
    )
    change = next(
        c for c in pull(client, reader)["changes"] if c["type"] == "annotation"
    )
    assert change["data"]["created_device_id"] is None
