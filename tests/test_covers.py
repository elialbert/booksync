"""Metadata and covers through upload, the cover endpoint and the CLI."""

import hashlib
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from epub_builders import OPF_PATH, SVG, jpeg, opf, png
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_books import post_book

from booksync.cli import main
from booksync.library.serialize import serialize_book
from booksync.models import Blob, Book, BookFile, SyncState, Token
from booksync.storage import BlobStore

METADATA = (
    '<dc:title id="t">The Cover Test</dc:title>'
    '<meta refines="#t" property="file-as">Cover Test, The</meta>'
    '<dc:creator id="a">Dee Writer</dc:creator>'
    '<meta refines="#a" property="file-as">Writer, Dee</meta>'
    "<dc:language>en</dc:language><dc:publisher>P</dc:publisher>"
    "<dc:date>2020-05-06</dc:date><dc:description>&lt;p&gt;Hi&lt;/p&gt;"
    "</dc:description><dc:identifier>urn:isbn:9780306406157</dc:identifier>"
    '<meta name="calibre:series" content="Tests"/>'
    '<meta name="calibre:series_index" content="1.5"/>'
)
COVER_ITEM = (
    '<item id="i" href="c.jpg" media-type="image/jpeg" properties="cover-image"/>'
)


def book_epub(epub_factory, *, image=None, metadata=METADATA, salt=""):
    extra = {"OEBPS/c.jpg": image} if image is not None else {}
    if salt:
        extra["OEBPS/salt.txt"] = salt.encode()
    manifest = COVER_ITEM if image is not None else ""
    return epub_factory(overrides={OPF_PATH: opf(metadata, manifest)}, extra=extra)


def test_upload_extracts_metadata_and_cover(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    image = jpeg(300, 400)
    image_sha = hashlib.sha256(image).hexdigest()
    response = post_book(client, user, book_epub(epub_factory, image=image))
    assert response.status_code == 201
    book = response.json()["book"]
    assert book["title"] == "The Cover Test"
    assert book["sort_title"] == "Cover Test, The"
    assert book["authors"] == [{"name": "Dee Writer", "sort_name": "Writer, Dee"}]
    assert (book["language"], book["publisher"], book["published"]) == (
        "en",
        "P",
        "2020-05-06",
    )
    assert book["description"] == "Hi"
    assert book["identifiers"] == [{"scheme": "isbn", "value": "9780306406157"}]
    assert (book["series"], book["series_index"]) == ("Tests", 1.5)
    assert book["cover_url"] == f"/v1/books/{book['id']}/cover"
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.field_meta == {}
        assert row.cover_sha256 == image_sha
        assert row.series_index == Decimal("1.5")
        blob = session.get(Blob, image_sha)
        assert (blob.size, blob.media_type) == (len(image), "image/jpeg")
        assert serialize_book(row)["cover_url"] == book["cover_url"]
    data_dir = client.app.state.settings.data_dir
    assert BlobStore(data_dir).path(image_sha).read_bytes() == image
    assert not list((data_dir / "tmp").iterdir())

    cover = client.get(book["cover_url"], headers=user.headers)
    assert cover.status_code == 200
    assert cover.content == image
    assert cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["etag"] == f'"sha256:{image_sha}"'
    assert cover.headers["x-content-type-options"] == "nosniff"
    assert cover.headers["content-length"] == str(len(image))
    for header in (cover.headers["etag"], f'W/{cover.headers["etag"]}, "x"', "*"):
        cached = client.get(
            book["cover_url"], headers={**user.headers, "If-None-Match": header}
        )
        assert cached.status_code == 304 and cached.content == b""
        assert cached.headers["etag"] == cover.headers["etag"]
    other = client.get(
        book["cover_url"], headers={**user.headers, "If-None-Match": '"other"'}
    )
    assert other.status_code == 200
    # Shared library: another user reads the same cover.
    assert (
        client.get(book["cover_url"], headers=library_users[1].headers).content == image
    )


def test_dedup_does_not_overwrite_edits(client, db_engine, library_users, epub_factory):
    first, second = library_users
    data = book_epub(epub_factory, image=png())
    book = post_book(client, first, data).json()["book"]
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        row.title = "Edited"
        row.authors = []
        row.field_meta = {"title": {"rev": 1, "device": str(first.device_id)}}
        session.commit()
    duplicate = post_book(client, second, data, filename="again.epub")
    assert duplicate.status_code == 200
    assert duplicate.json()["book"]["title"] == "Edited"
    assert duplicate.json()["book"]["authors"] == []
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Blob)) == 2


@pytest.mark.parametrize("image", [None, SVG, b"\xff\xd8\xff not really"])
def test_no_cover(client, db_engine, library_users, epub_factory, image):
    user = library_users[0]
    response = post_book(client, user, book_epub(epub_factory, image=image))
    assert response.status_code == 201
    book = response.json()["book"]
    assert book["cover_url"] is None
    cover = client.get(f"/v1/books/{book['id']}/cover", headers=user.headers)
    assert cover.status_code == 404
    assert cover.json()["code"] == "no_cover"
    with Session(db_engine) as session:
        # Only the EPUB blob: rejected images are never stored.
        assert session.scalar(select(func.count()).select_from(Blob)) == 1


def test_minimal_opf_upload_still_works(client, library_users, epub_factory):
    user = library_users[0]
    response = post_book(
        client, user, book_epub(epub_factory, metadata=""), filename="f.epub"
    )
    assert response.status_code == 201
    book = response.json()["book"]
    assert book["title"] == book["sort_title"] == "f"
    assert book["authors"] == book["identifiers"] == []
    assert book["series"] is book["series_index"] is book["cover_url"] is None


def test_cover_endpoint_errors_and_scopes(
    client, db_engine, library_users, epub_factory
):
    user = library_users[0]
    book = post_book(client, user, book_epub(epub_factory, image=png())).json()["book"]
    missing = client.get(f"/v1/books/{uuid4()}/cover", headers=user.headers)
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert client.get(book["cover_url"]).status_code == 401
    with Session(db_engine) as session:
        token = session.get(Token, user.token_id)
        token.scopes = ["read"]
        token.kind = "api"
        session.commit()
    assert client.get(book["cover_url"], headers=user.headers).status_code == 200
    # A cover blob of a non-raster type is never served, whatever the row says.
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        session.get(Blob, row.cover_sha256).media_type = "image/svg+xml"
        session.commit()
    response = client.get(book["cover_url"], headers=user.headers)
    assert (response.status_code, response.json()["code"]) == (404, "no_cover")


@pytest.fixture
def cli_env(client, monkeypatch):
    settings = client.app.state.settings
    monkeypatch.setenv("BOOKSYNC_DATABASE_URL", settings.database_url)
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", str(settings.data_dir))


def test_reextract_cli(client, db_engine, library_users, epub_factory, cli_env, capsys):
    user = library_users[0]
    image = png()
    ids = [
        post_book(
            client, user, book_epub(epub_factory, image=image, salt=str(n))
        ).json()["book"]["id"]
        for n in range(3)
    ]
    edited, cleared, untouched = (UUID(book_id) for book_id in ids)
    with Session(db_engine) as session:
        for book_id in (edited, cleared):
            row = session.get(Book, book_id)
            row.title = row.sort_title = "Old"
            row.authors = []
            row.cover_sha256 = None
        session.get(Book, edited).field_meta = {
            "title": {"rev": 9, "device": str(user.device_id)}
        }
        head = session.get(SyncState, 1).head_rev
        session.commit()
    assert main(["books", "reextract"]) == 0
    assert "Checked 3 books: 2 updated, 0 failed." in capsys.readouterr().out
    with Session(db_engine) as session:
        row = session.get(Book, edited)
        # The edited title and its sort key stay; the rest is re-extracted.
        assert (row.title, row.sort_title) == ("Old", "Old")
        assert row.authors == [{"name": "Dee Writer", "sort_name": "Writer, Dee"}]
        assert row.cover_sha256 == hashlib.sha256(image).hexdigest()
        restored = session.get(Book, cleared)
        assert (restored.title, restored.sort_title) == (
            "The Cover Test",
            "Cover Test, The",
        )
        assert {row.rev, restored.rev} == {head + 1, head + 2}
        assert restored.field_meta == {}
        assert session.get(Book, untouched).rev <= head
        assert session.get(SyncState, 1).head_rev == head + 2
    # Nothing left to change; a missing blob is reported as a failure.
    assert main(["books", "reextract"]) == 0
    assert "0 updated, 0 failed" in capsys.readouterr().out
    with Session(db_engine) as session:
        sha256 = session.get(Book, untouched).files[0].blob_sha256
    BlobStore(client.app.state.settings.data_dir).path(sha256).unlink()
    assert main(["books", "reextract"]) == 1
    assert "1 failed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "series",
    [
        '<meta name="calibre:series" content="S"/>'
        '<meta name="calibre:series_index" content="1e-20000"/>',
        '<meta property="belongs-to-collection" id="s">S</meta>'
        '<meta refines="#s" property="group-position">1e-20000</meta>',
    ],
)
def test_extreme_series_index_still_uploads(
    client, db_engine, library_users, epub_factory, series
):
    # Regression (PR #9 review): Postgres numeric allows at most 16383
    # fractional digits, so this used to fail the insert.
    response = post_book(
        client,
        library_users[0],
        book_epub(epub_factory, metadata="<dc:title>T</dc:title>" + series),
    )
    assert response.status_code == 201
    assert response.json()["book"]["series_index"] == 0.0


def test_reextract_skips_book_without_epub_file(
    client, db_engine, library_users, epub_factory, cli_env, capsys, caplog
):
    user = library_users[0]
    book_id = UUID(
        post_book(client, user, book_epub(epub_factory)).json()["book"]["id"]
    )
    with Session(db_engine) as session:
        for file in session.scalars(
            select(BookFile).where(BookFile.book_id == book_id)
        ):
            session.delete(file)
        session.commit()
    assert main(["books", "reextract"]) == 1
    assert "1 failed" in capsys.readouterr().out
    assert "no EPUB file" in caplog.text
