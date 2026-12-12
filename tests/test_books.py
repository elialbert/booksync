import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from urllib.parse import unquote
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.library import upload
from booksync.library.serialize import serialize_book
from booksync.models import Blob, Book, BookFile, SyncState
from booksync.storage import BlobStore


def post_book(client, user, payload, filename="tiny.epub", **kwargs):
    return client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": (filename, payload, "application/epub+zip")},
        **kwargs,
    )


def counts_and_rev(engine):
    with Session(engine) as session:
        return (
            *(
                session.scalar(select(func.count()).select_from(model))
                for model in (Book, Blob, BookFile)
            ),
            session.get(SyncState, 1).head_rev,
        )


def test_upload_shared_library_and_dedup(
    client, db_engine, library_users, epub_factory
):
    data = epub_factory("A tiny book")
    sha256 = hashlib.sha256(data).hexdigest()
    first, second = library_users
    response = post_book(client, first, data, data={"sha256": sha256.upper()})
    assert response.status_code == 201
    result = response.json()
    assert result["deduplicated"] is False
    book = result["book"]
    assert book["rev"] == 1
    assert book["title"] == book["sort_title"] == "A tiny book"
    assert book["file"] == {
        "sha256": sha256,
        "size": len(data),
        "fingerprint": f"epub:{sha256}:{len(data)}",
        "url": f"/v1/books/{book['id']}/file",
    }
    assert book["cover_url"] is None
    assert book["search_index"] == "pending"
    assert book["authors"] == book["tags"] == book["identifiers"] == []
    assert book["removed"] is False
    assert book["created_at"].endswith("Z") and book["updated_at"].endswith("Z")
    assert UUID(book["id"]).version == 4
    for user in (first, second):
        duplicate = post_book(client, user, data, filename="another-name.epub")
        assert duplicate.status_code == 200
        assert duplicate.json() == {"book": book, "deduplicated": True}
    assert counts_and_rev(db_engine) == (1, 1, 1, 1)
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.field_meta == {}
        assert serialize_book(row) == {
            key: value for key, value in book.items() if key not in {"id", "rev"}
        }
        for model in (Book, Blob, BookFile):
            assert "user_id" not in model.__table__.columns
    assert client.get("/v1/books", headers=second.headers).json() == {
        "items": [book],
        "next_page_token": None,
    }
    detail = client.get(f"/v1/books/{book['id']}", headers=second.headers)
    assert detail.status_code == 200
    assert detail.json() == {**book, "position": None, "favorite": False}
    download = client.get(book["file"]["url"], headers=second.headers)
    assert download.status_code == 200 and download.content == data
    target = BlobStore(client.app.state.settings.data_dir).path(sha256)
    assert target.read_bytes() == data
    assert not list((client.app.state.settings.data_dir / "tmp").iterdir())


def test_remove_noop_and_reupload_restore(
    client, db_engine, library_users, epub_factory
):
    first, second = library_users
    data = epub_factory()
    book = post_book(client, first, data).json()["book"]
    path = f"/v1/books/{book['id']}"
    response = client.delete(path, headers=second.headers)
    assert response.status_code == 204 and response.content == b""
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.removed_at is not None
        assert row.rev == 2
        assert row.field_meta == {
            "removed": {"rev": 2, "device": str(second.device_id)}
        }
        removed_at, updated_at = row.removed_at, row.updated_at
    assert client.get("/v1/books", headers=first.headers).json()["items"] == []
    removed = client.get("/v1/books?removed=true", headers=first.headers).json()[
        "items"
    ]
    assert len(removed) == 1 and removed[0]["removed"] is True
    assert client.delete(path, headers=first.headers).status_code == 204
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert (row.rev, row.removed_at, row.updated_at) == (2, removed_at, updated_at)
        assert session.get(SyncState, 1).head_rev == 2
    restored = post_book(client, first, data)
    assert restored.status_code == 200
    assert restored.json()["deduplicated"] is True
    assert restored.json()["book"]["id"] == book["id"]
    assert restored.json()["book"]["removed"] is False
    assert restored.json()["book"]["rev"] == 3
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.removed_at is None
        assert row.field_meta == {"removed": {"rev": 3, "device": str(first.device_id)}}
    assert (
        client.delete(path, headers={**second.headers, "If-Match": '"1"'}).status_code
        == 409
    )
    assert counts_and_rev(db_engine) == (1, 1, 1, 3)
    assert client.delete(path + "?purge=true", headers=first.headers).status_code == 204
    assert counts_and_rev(db_engine) == (1, 1, 0, 4)


def test_two_users_concurrent_uploads_converge(
    client, db_engine, library_users, epub_factory, monkeypatch
):
    barrier = Barrier(2)
    real_lock = upload.lock_sync_state

    def lock_together(session):
        barrier.wait(timeout=10)
        return real_lock(session)

    monkeypatch.setattr(upload, "lock_sync_state", lock_together)
    data = epub_factory()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post_book, client, user, data) for user in library_users]
        responses = [future.result(timeout=15) for future in futures]
    assert sorted(response.status_code for response in responses) == [200, 201]
    assert len({response.json()["book"]["id"] for response in responses}) == 1
    assert sorted(response.json()["deduplicated"] for response in responses) == [
        False,
        True,
    ]
    assert counts_and_rev(db_engine) == (1, 1, 1, 1)
    assert not list((client.app.state.settings.data_dir / "tmp").iterdir())


def test_existing_orphan_blob_row_and_different_bytes(
    client, db_engine, library_users, epub_factory
):
    data = epub_factory("Same title")
    sha256 = hashlib.sha256(data).hexdigest()
    with Session(db_engine) as session:
        session.add(
            Blob(sha256=sha256, size=len(data), media_type="application/epub+zip")
        )
        session.commit()
    assert post_book(client, library_users[0], data).status_code == 201
    # The same title with different bytes remains a separate logical book.
    different = epub_factory("Same title", extra={"extra": b"different bytes"})
    assert post_book(client, library_users[1], different).status_code == 201
    assert counts_and_rev(db_engine) == (2, 2, 2, 2)


@pytest.mark.parametrize(
    "checksum,status,code",
    [
        ("0" * 64, 422, "checksum_mismatch"),
        ("../../outside", 422, "validation_failed"),
        ("g" * 64, 422, "validation_failed"),
    ],
)
def test_checksum_failure_never_installs(
    client, db_engine, library_users, epub_factory, checksum, status, code
):
    response = post_book(
        client, library_users[0], epub_factory(), data={"sha256": checksum}
    )
    assert response.status_code == status
    assert response.json()["code"] == code
    assert counts_and_rev(db_engine) == (0, 0, 0, 0)
    root = client.app.state.settings.data_dir
    assert not list((root / "tmp").iterdir())
    assert not (root / "blobs").exists()


@pytest.mark.parametrize("kind", ["not_zip", "path", "bomb", "many_entries", "xml"])
def test_invalid_upload(client, db_engine, library_users, epub_factory, kind):
    data = {
        "not_zip": lambda: b"invalid epub",
        "path": lambda: epub_factory(extra={"../escape": b"bad"}),
        "bomb": lambda: epub_factory(
            extra={"bomb": b"x" * 2_000_000}, compression=ZIP_DEFLATED
        ),
        "many_entries": lambda: epub_factory(
            extra={f"empty-{i}": b"" for i in range(10_000)}
        ),
        "xml": lambda: epub_factory(overrides={"OEBPS/book.opf": b"<unclosed>"}),
    }[kind]()
    response = post_book(client, library_users[0], data)
    assert response.status_code == 422
    expected = "unsupported_format" if kind == "not_zip" else "invalid_epub"
    assert response.json()["code"] == expected
    assert response.headers["content-type"] == "application/problem+json"
    assert counts_and_rev(db_engine) == (0, 0, 0, 0)
    root = client.app.state.settings.data_dir
    assert not list((root / "tmp").iterdir())
    assert not (root / "blobs").exists()


def test_upload_size_limit_without_content_length(client, db_engine, library_users):
    client.app.state.settings.max_upload_mb = 1

    def body():
        yield (
            b'--boundary\r\nContent-Disposition: form-data; name="file"; '
            b'filename="a.epub"\r\n\r\n'
        )
        for _ in range(17):
            yield b"a" * 65_536
        yield b"\r\n--boundary--\r\n"

    response = client.post(
        "/v1/books",
        content=body(),
        headers={
            **library_users[0].headers,
            "Content-Type": "multipart/form-data; boundary=boundary",
        },
    )
    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"
    assert counts_and_rev(db_engine) == (0, 0, 0, 0)
    assert not list((client.app.state.settings.data_dir / "tmp").iterdir())


@pytest.mark.parametrize("excess,status", [(0, 201), (1, 413)])
def test_file_size_limit_boundary(client, library_users, epub_factory, excess, status):
    client.app.state.settings.max_upload_mb = 1
    base_size = len(epub_factory(extra={"padding": b""}))
    data = epub_factory(extra={"padding": b"x" * (1024**2 - base_size + excess)})
    assert len(data) == 1024**2 + excess
    response = post_book(client, library_users[0], data)
    assert response.status_code == status
    assert not list((client.app.state.settings.data_dir / "tmp").iterdir())


@pytest.mark.parametrize(
    "body,status",
    [
        (
            b'--b\r\nContent-Disposition: form-data; name="file"; '
            b'filename="a.epub"\r\n\r\nbroken',
            400,
        ),
        (
            b'--b\r\nContent-Disposition: form-data; name="sha256"\r\n'
            b"\r\na\r\n--b--\r\n",
            422,
        ),
        (b"invalid multipart", 400),
    ],
)
def test_malformed_multipart(client, library_users, body, status):
    response = client.post(
        "/v1/books",
        content=body,
        headers={
            **library_users[0].headers,
            "Content-Type": "multipart/form-data; boundary=b",
        },
    )
    assert response.status_code == status
    assert not list((client.app.state.settings.data_dir / "tmp").iterdir())


def test_upload_requires_multipart(client, library_users):
    response = client.post(
        "/v1/books", json={"file": "bad"}, headers=library_users[0].headers
    )
    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_media_type"


def test_list_filters_sort_and_pagination(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    ids = []
    for title in ["Zulu", "Alpha", "Alpha"]:
        data = epub_factory(title, extra={"unique": str(len(ids)).encode()})
        ids.append(post_book(client, user, data).json()["book"]["id"])
    with Session(db_engine) as session:
        row = session.get(Book, UUID(ids[0]))
        row.authors = [{"name": "An Author", "sort_name": "Author, An"}]
        row.series = "A series"
        row.tags = ["fiction"]
        session.commit()
    assert [
        book["title"]
        for book in client.get("/v1/books", headers=user.headers).json()["items"]
    ] == ["Alpha", "Alpha", "Zulu"]
    seen = []
    params = {"limit": 1}
    while True:
        response = client.get("/v1/books", headers=user.headers, params=params)
        assert response.status_code == 200
        result = response.json()
        seen += [book["id"] for book in result["items"]]
        if result["next_page_token"] is None:
            break
        params["page_token"] = result["next_page_token"]
    assert len(seen) == len(set(seen)) == 3
    assert seen[-1] == ids[0]
    added = client.get("/v1/books?sort=added", headers=user.headers).json()["items"]
    assert [book["id"] for book in added] == ids[::-1]
    first = client.get("/v1/books?sort=added&limit=1", headers=user.headers).json()
    next_page = client.get(
        "/v1/books",
        headers=user.headers,
        params={
            "sort": "added",
            "limit": 1,
            "page_token": first["next_page_token"],
        },
    ).json()
    assert next_page["items"][0]["id"] == ids[1]
    for query in ["zulu", "an author", "a series"]:
        result = client.get(
            "/v1/books", headers=user.headers, params={"q": query}
        ).json()
        assert [book["id"] for book in result["items"]] == [ids[0]]
    assert client.get("/v1/books?q=%25", headers=user.headers).json()["items"] == []
    tagged = client.get("/v1/books?tag=fiction", headers=user.headers).json()["items"]
    assert [book["id"] for book in tagged] == [ids[0]]
    assert client.get("/v1/books?limit=501", headers=user.headers).status_code == 422
    assert (
        client.get("/v1/books?page_token=invalid", headers=user.headers).status_code
        == 400
    )
    assert (
        client.get(
            "/v1/books",
            headers=user.headers,
            params={
                "sort": "title",
                "page_token": first["next_page_token"],
            },
        ).status_code
        == 400
    )


def test_unknown_and_purged_books(client, db_engine, library_users, epub_factory):
    user = library_users[0]
    for book_id in [
        str(uuid4()),
        post_book(client, user, epub_factory()).json()["book"]["id"],
    ]:
        with Session(db_engine) as session:
            row = session.get(Book, UUID(book_id))
            if row is not None:
                row.purged_at = datetime.now(UTC)
                session.commit()
        for suffix, method in [
            ("", client.get),
            ("/file", client.get),
            ("", client.delete),
        ]:
            response = method(f"/v1/books/{book_id}{suffix}", headers=user.headers)
            assert response.status_code == 404
            assert response.json()["code"] == "not_found"
    assert client.get("/v1/books", headers=user.headers).json()["items"] == []


def test_read_write_scopes(client, db_engine, library_users, epub_factory):
    user = library_users[0]
    data = epub_factory()
    book = post_book(client, user, data).json()["book"]
    with Session(db_engine) as session:
        from booksync.models import Token

        token = session.get(Token, user.token_id)
        token.scopes = ["read"]
        token.kind = "api"
        session.commit()
    for path in ["/v1/books", f"/v1/books/{book['id']}", book["file"]["url"]]:
        assert client.get(path, headers=user.headers).status_code == 200
        assert client.get(path).status_code == 401
    assert post_book(client, user, data).status_code == 403
    assert (
        client.delete(f"/v1/books/{book['id']}", headers=user.headers).status_code
        == 403
    )


def test_download_headers_ranges_and_conditionals(client, library_users, epub_factory):
    user = library_users[0]
    data = epub_factory()
    book = post_book(client, user, data, filename="original.epub").json()["book"]
    url = book["file"]["url"]
    full = client.get(url, headers=user.headers)
    sha256 = hashlib.sha256(data).hexdigest()
    etag = f'"sha256:{sha256}"'
    assert full.status_code == 200 and full.content == data
    assert full.headers["etag"] == etag
    assert (
        full.headers["content-digest"]
        == f"sha-256=:{base64.b64encode(bytes.fromhex(sha256)).decode()}:"
    )
    assert full.headers["content-type"] == "application/epub+zip"
    assert full.headers["accept-ranges"] == "bytes"
    assert full.headers["x-content-type-options"] == "nosniff"
    assert full.headers["content-length"] == str(len(data))
    assert "filename*=UTF-8''original.epub" in full.headers["content-disposition"]
    for range_value, start, stop in [
        ("bytes=2-10", 2, 11),
        ("bytes=10-", 10, len(data)),
        ("bytes=-10", len(data) - 10, len(data)),
        ("bytes=0-999999", 0, len(data)),
        ("bytes=-999999", 0, len(data)),
    ]:
        response = client.get(
            url, headers={**user.headers, "Range": range_value, "If-Range": etag}
        )
        assert response.status_code == 206
        assert response.content == data[start:stop]
        assert (
            response.headers["content-range"] == f"bytes {start}-{stop - 1}/{len(data)}"
        )
        assert response.headers["content-length"] == str(stop - start)
        assert response.headers["content-digest"] == full.headers["content-digest"]
    for validator in ['"different"', f"W/{etag}", "Wed, 21 Oct 2015 07:28:00 GMT"]:
        response = client.get(
            url, headers={**user.headers, "Range": "bytes=0-9", "If-Range": validator}
        )
        assert response.status_code == 200 and response.content == data
    for validator in [etag, f"W/{etag}", f'"other", {etag}', "*"]:
        response = client.get(
            url,
            headers={**user.headers, "If-None-Match": validator, "Range": "bytes=0-9"},
        )
        assert response.status_code == 304 and response.content == b""
        assert response.headers["etag"] == etag
    response = client.get(url, headers={**user.headers, "If-None-Match": '"other"'})
    assert response.status_code == 200 and response.content == data
    for range_value in [
        "bytes=999999-",
        "bytes=10-2",
        "bytes=-0",
        "bytes=-",
    ]:
        response = client.get(url, headers={**user.headers, "Range": range_value})
        assert response.status_code == 416
        assert response.headers["content-range"] == f"bytes */{len(data)}"
        assert response.json()["code"] == "range_not_satisfiable"
    for range_value in ["items=0-9", "bytes=0-1,3-4", "bytes=999999-,0-1"]:
        response = client.get(url, headers={**user.headers, "Range": range_value})
        assert response.status_code == 200
        assert response.content == data
        assert response.headers["content-length"] == str(len(data))
        assert "content-range" not in response.headers


def test_content_disposition_sanitizes_untrusted_filename(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    book = post_book(client, user, epub_factory()).json()["book"]
    # Bypass the HTTP client's own filename escaping to exercise legacy database
    # values as well as values our upload parser has already sanitized.
    with Session(db_engine) as session:
        file = session.scalar(select(BookFile))
        file.filename = '../café"\r\nInjected: x\\book.epub'
        session.commit()
    response = client.get(book["file"]["url"], headers=user.headers)
    assert response.status_code == 200
    header = response.headers["content-disposition"]
    ascii_part, encoded_part = header.split("; filename*=UTF-8''")
    assert ascii_part.isascii() and ascii_part.count('"') == 2
    decoded = unquote(encoded_part)
    assert "café" in decoded
    for forbidden in ['"', "\r", "\n", "/", "\\"]:
        assert forbidden not in decoded
    assert "injected" not in response.headers


def test_upload_with_many_authors_is_stored_truncated(
    client, library_users, epub_factory
):
    from epub_builders import OPF_PATH, opf

    creators = "".join(f"<dc:creator>Author {n}</dc:creator>" for n in range(60))
    data = epub_factory(
        overrides={OPF_PATH: opf(f"<dc:title>Many</dc:title>{creators}")}
    )
    book = post_book(client, library_users[0], data).json()["book"]
    assert len(book["authors"]) == 32


def test_delete_stale_if_match_conflict_returns_current_row(
    client, library_users, epub_factory
):
    first, second = library_users
    book = post_book(client, first, epub_factory()).json()["book"]
    path = f"/v1/books/{book['id']}"
    stale = f'"{book["rev"]}"'
    # Another device un-removes/edits the same field after `stale`.
    assert client.delete(path, headers=first.headers).status_code == 204
    post_book(client, first, epub_factory())  # re-upload restores (new rev)
    current = client.get(path, headers=first.headers).json()
    assert current["rev"] > book["rev"] and current["removed"] is False
    response = client.delete(path, headers={**second.headers, "If-Match": stale})
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "precondition_failed"
    assert body["entity"]["rev"] == current["rev"]
    fresh = f'"{current["rev"]}"'
    assert (
        client.delete(path, headers={**second.headers, "If-Match": fresh}).status_code
        == 204
    )


def test_delete_stale_if_match_without_conflict_still_deletes(
    client, library_users, epub_factory
):
    first, second = library_users
    book = post_book(client, first, epub_factory()).json()["book"]
    path = f"/v1/books/{book['id']}"
    stale = f'"{book["rev"]}"'
    # An unrelated field changes after `stale`; `removed` is untouched.
    assert (
        client.patch(path, headers=first.headers, json={"tags": ["later"]}).status_code
        == 200
    )
    current = client.get(path, headers=first.headers).json()
    assert current["rev"] > book["rev"]
    response = client.delete(path, headers={**second.headers, "If-Match": stale})
    assert response.status_code == 204
    assert client.get(path, headers=first.headers).json()["removed"] is True


def test_download_of_book_without_epub_file_is_404(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    book = post_book(client, user, epub_factory()).json()["book"]
    with Session(db_engine) as session:
        for file in session.scalars(
            select(BookFile).where(BookFile.book_id == UUID(book["id"]))
        ):
            session.delete(file)
        session.commit()
    response = client.get(f"/v1/books/{book['id']}/file", headers=user.headers)
    assert response.status_code == 404, response.text
