import threading
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from booksync import jobs
from booksync.epub.safezip import UnsafeZip
from booksync.epub.text import extract_text
from booksync.main import create_app
from booksync.models import Blob, Book, BookFile, BookText, Tenant, Token
from booksync.search.indexer import index_pending
from booksync.search.query import SEARCH_SQL


@pytest.fixture
def search_epub(epub_factory):
    def make(*, language="en", title="Search book", chapters=None, raw=None):
        chapters = (
            chapters
            if chapters is not None
            else [
                "<p>A quiet opening chapter.</p>",
                "<p>" + "A calm garden. " * 130 + "</p>"
                "<p>Before dawn the athlete runs swiftly under blue lanterns. "
                "Rabbits rest.</p>",
                "<p>Wolves run slowly beneath red lanterns.</p>",
            ]
        )
        manifest = "".join(
            f'<item id="c{i}" href="Text/{i}.xhtml" '
            'media-type="application/xhtml+xml"/>'
            for i in reversed(range(len(chapters)))
        )
        spine = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        opf = (
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{title}</dc:title><dc:language>{language}</dc:language>"
            f"</metadata><manifest>{manifest}</manifest><spine>{spine}</spine></package>"
        )
        files = {
            f"OEBPS/Text/{i}.xhtml": (
                '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                "<title>Hidden title</title><style>hiddenstyle</style></head>"
                f"<body>{body}</body></html>"
            ).encode()
            for i, body in enumerate(chapters)
        }
        files.update({f"OEBPS/Text/{i}.xhtml": data for i, data in (raw or {}).items()})
        return epub_factory(overrides={"OEBPS/book.opf": opf.encode()}, extra=files)

    return make


def upload(client, user, data):
    response = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("search.epub", data, "application/epub+zip")},
    )
    assert response.status_code == 201, response.text
    return response.json()["book"]


def sweep(client, db_engine):
    with Session(db_engine) as session:
        index_pending(session, client.app.state.settings)


def query(client, user, q="running", **params):
    response = client.get("/v1/search", headers=user.headers, params={"q": q, **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_extract_spine_blocks_and_offsets(tmp_path, search_epub):
    path = tmp_path / "book.epub"
    path.write_bytes(
        search_epub(
            chapters=[
                "<p>First <em>inline</em> &amp; words.</p>"
                "<script>hiddenscript</script><style>hiddenstyle</style><p>Second.</p>",
                "<p>" + "x" * 2100 + "</p><p>Last.</p>",
            ]
        )
    )
    chunks = list(extract_text(path))
    assert chunks[0].text == "First inline & words.\nSecond."
    assert [(c.href, c.spine_index) for c in chunks] == [
        ("OEBPS/Text/0.xhtml", 0),
        ("OEBPS/Text/1.xhtml", 1),
        ("OEBPS/Text/1.xhtml", 1),
    ]
    assert [c.char_start for c in chunks] == [0, 0, 2000]
    assert chunks[1].text + chunks[2].text == "x" * 2100 + "\nLast."
    assert all(len(c.text) <= 2000 for c in chunks)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_long_paragraph_keeps_words_searchable(
    client,
    db_engine,
    library_users,
    epub_factory,
    encoding,
):
    paragraph = "prefix " * 285 + "running rapidly élan"
    chapter = f"<html><body><p>{paragraph}</p></body></html>".encode(encoding)
    upload(
        client,
        library_users[0],
        epub_factory(
            overrides={
                "OEBPS/chapter.xhtml": chapter,
            }
        ),
    )
    sweep(client, db_engine)
    hit = query(client, library_users[0], "runs")["hits"][0]
    assert hit["locator"]["text"]["highlight"] == "running"
    assert hit["locator"]["text"]["after"] == " rapidly élan"
    assert 0.9 < hit["locator"]["locations"]["progression"] < 1


def test_extract_chunks_preserve_block_offsets(tmp_path, search_epub):
    path = tmp_path / "book.epub"
    path.write_bytes(search_epub())
    chunks = list(extract_text(path))
    chapter = [c for c in chunks if c.spine_index == 1]
    assert len(chapter) == 2
    assert chapter[1].char_start == len(chapter[0].text) + 1
    assert chapter[1].text.startswith("Before dawn")


@pytest.mark.parametrize("href", ["../../escape.xhtml", "https://example.org/a.xhtml"])
def test_extract_rejects_unsafe_spine_href(tmp_path, epub_factory, href):
    path = tmp_path / "book.epub"
    path.write_bytes(
        epub_factory(
            overrides={
                "OEBPS/book.opf": (
                    '<package><manifest><item id="c" href="'
                    + href
                    + '" media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c"/></spine></package>'
                ).encode()
            }
        )
    )
    with pytest.raises(UnsafeZip):
        list(extract_text(path))


@pytest.mark.parametrize("language", ["en", "fr"])
def test_search_stemming_chapters_shared_library_and_locators(
    client,
    db_engine,
    library_users,
    search_epub,
    language,
):
    book = upload(client, library_users[0], search_epub(language=language))
    assert book["search_index"] == "pending"
    before = query(client, library_users[1])
    assert before == {
        "hits": [],
        "next_page_token": None,
        "index_pending": [book["id"]],
    }
    sweep(client, db_engine)
    result = query(client, library_users[1], "running -wolves")
    assert result["index_pending"] == []
    assert len(result["hits"]) == 1
    hit = result["hits"][0]
    assert hit["book_id"] == book["id"] and hit["book_title"] == "Search book"
    assert "<mark>runs</mark>" in hit["snippet"]
    assert hit["rank"] > 0
    locator = hit["locator"]
    assert locator["href"] == "OEBPS/Text/1.xhtml"
    assert locator["type"] == "application/xhtml+xml"
    assert locator["text"] == {
        "before": "Before dawn the athlete ",
        "highlight": "runs",
        "after": " swiftly under blue lanterns. Rabbits rest.",
    }
    assert 0.9 < locator["locations"]["progression"] < 1
    assert (
        client.get(f"/v1/books/{book['id']}", headers=library_users[1].headers).json()[
            "search_index"
        ]
        == "ready"
    )
    phrase = query(client, library_users[1], '"blue lanterns"')["hits"]
    assert len(phrase) == 1
    assert phrase[0]["locator"]["text"]["highlight"] == "blue lanterns"
    assert query(client, library_users[1], '"lanterns blue"')["hits"] == []
    assert len(query(client, library_users[1], "rabbits or wolves")["hits"]) == 2
    assert query(client, library_users[1], "hiddenstyle")["hits"] == []


def test_search_paging_filter_and_removed_books(
    client,
    db_engine,
    library_users,
    search_epub,
):
    first = upload(client, library_users[0], search_epub())
    second = upload(client, library_users[0], search_epub(title="Other book"))
    pending = upload(client, library_users[0], search_epub(title="Pending book"))
    with Session(db_engine) as session:
        file = session.scalar(
            select(BookFile).where(BookFile.book_id == UUID(pending["id"]))
        )
        file.index_state = "failed"
        session.commit()
    sweep(client, db_engine)
    expected = query(client, library_users[1])["hits"]
    assert len(expected) == 4
    hits, token = [], None
    while True:
        page = query(
            client,
            library_users[1],
            limit=1,
            **({"page_token": token} if token else {}),
        )
        assert page["index_pending"] == [pending["id"]]
        hits.extend(page["hits"])
        token = page["next_page_token"]
        if not token:
            break
        assert len(hits) <= 4
    assert hits == expected
    assert [h["rank"] for h in hits] == sorted((h["rank"] for h in hits), reverse=True)
    filtered = query(client, library_users[1], book_id=first["id"])
    assert len(filtered["hits"]) == 2
    assert {h["book_id"] for h in filtered["hits"]} == {first["id"]}
    token = query(client, library_users[0], limit=1)["next_page_token"]
    for params in (
        {"q": "lanterns", "page_token": token},
        {"q": "running", "book_id": first["id"], "page_token": token},
        {"q": "running", "page_token": "bad!"},
    ):
        assert (
            client.get(
                "/v1/search", headers=library_users[0].headers, params=params
            ).status_code
            == 400
        )
    for book in (first, pending):
        assert (
            client.delete(
                f"/v1/books/{book['id']}", headers=library_users[0].headers
            ).status_code
            == 204
        )
    result = query(client, library_users[1])
    assert {h["book_id"] for h in result["hits"]} == {second["id"]}
    assert result["index_pending"] == []
    assert query(client, library_users[1], book_id=first["id"])["hits"] == []
    assert (
        client.delete(
            f"/v1/books/{second['id']}?purge=true", headers=library_users[0].headers
        ).status_code
        == 204
    )
    assert query(client, library_users[1])["hits"] == []


def test_indexer_failure_rolls_back_partial_chunks_and_continues(
    client,
    db_engine,
    library_users,
    search_epub,
    monkeypatch,
):
    import booksync.search.indexer as indexer

    bad = upload(client, library_users[0], search_epub(title="Broken"))
    good = upload(client, library_users[0], search_epub(title="Good"))
    original = indexer.extract_text
    bad_sha = bad["file"]["sha256"]

    def fail_late(path):
        if path.name == bad_sha:
            chunk = next(original(path))
            # Force a batch to be inserted before extraction fails.
            for _ in range(101):
                yield chunk
            raise ValueError("synthetic extraction failure")
        yield from original(path)

    monkeypatch.setattr(indexer, "extract_text", fail_late)
    sweep(client, db_engine)
    with Session(db_engine) as session:
        assert (
            session.scalar(
                select(BookFile.index_state).where(BookFile.blob_sha256 == bad_sha)
            )
            == "failed"
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(BookText)
                .where(BookText.blob_sha256 == bad_sha)
            )
            == 0
        )
    result = query(client, library_users[0])
    assert result["index_pending"] == [bad["id"]]
    assert {h["book_id"] for h in result["hits"]} == {good["id"]}


def test_indexer_skip_locked_and_reuses_existing_blob_text(
    client,
    db_engine,
    library_users,
    search_epub,
    monkeypatch,
):
    first = upload(client, library_users[0], search_epub())
    second = upload(client, library_users[0], search_epub(title="Second"))
    with Session(db_engine) as locked:
        file = locked.scalar(
            select(BookFile)
            .where(BookFile.book_id == UUID(first["id"]))
            .with_for_update()
        )
        sweep(client, db_engine)
        assert file.index_state == "pending"
        with Session(db_engine) as session:
            assert (
                session.scalar(
                    select(BookFile.index_state).where(
                        BookFile.book_id == UUID(second["id"])
                    )
                )
                == "ready"
            )
    sweep(client, db_engine)
    with Session(db_engine) as session:
        count = session.scalar(select(func.count()).select_from(BookText))
        file = session.scalar(
            select(BookFile).where(BookFile.book_id == UUID(first["id"]))
        )
        file.index_state = "pending"
        session.commit()

    def unexpected(path):
        raise AssertionError("already indexed blob must not be extracted again")

    monkeypatch.setattr("booksync.search.indexer.extract_text", unexpected)
    sweep(client, db_engine)
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(BookText)) == count
        assert (
            session.scalar(
                select(BookFile.index_state).where(
                    BookFile.book_id == UUID(first["id"])
                )
            )
            == "ready"
        )


def test_missing_chapter_marks_failed(client, db_engine, library_users, epub_factory):
    book = upload(
        client, library_users[0], epub_factory(overrides={"OEBPS/chapter.xhtml": None})
    )
    sweep(client, db_engine)
    assert (
        client.get(f"/v1/books/{book['id']}", headers=library_users[0].headers).json()[
            "search_index"
        ]
        == "failed"
    )


def test_empty_book_becomes_ready(client, db_engine, library_users, search_epub):
    book = upload(client, library_users[0], search_epub(chapters=["<p> </p>"]))
    sweep(client, db_engine)
    assert query(client, library_users[0])["index_pending"] == []
    assert (
        client.get(f"/v1/books/{book['id']}", headers=library_users[0].headers).json()[
            "search_index"
        ]
        == "ready"
    )


def test_index_job_sweeps_on_startup(
    client, db_engine, library_users, search_epub, monkeypatch
):
    book = upload(client, library_users[0], search_epub())
    ran = threading.Event()

    def observed(session, settings):
        index_pending(session, settings)
        ran.set()

    monkeypatch.setattr(jobs, "index_pending", observed)
    settings = client.app.state.settings.model_copy(update={"jobs_enabled": True})
    with TestClient(create_app(settings)):
        assert ran.wait(timeout=5)
    assert {h["book_id"] for h in query(client, library_users[1])["hits"]} == {
        book["id"]
    }


def test_search_requires_read_scope_and_valid_input(client, db_engine, library_users):
    assert client.get("/v1/search?q=running").status_code == 401
    for params in (
        {},
        {"q": ""},
        {"q": "a\x00"},
        {"q": "a", "limit": 0},
        {"q": "a", "book_id": "bad"},
    ):
        assert (
            client.get(
                "/v1/search", headers=library_users[0].headers, params=params
            ).status_code
            == 422
        )
    for q in ("the", "!!!", '"', "   "):
        assert query(client, library_users[0], q)["hits"] == []
    with Session(db_engine) as session:
        session.get(Token, library_users[0].token_id).scopes = ["write"]
        session.commit()
    assert (
        client.get("/v1/search?q=a", headers=library_users[0].headers).status_code
        == 403
    )


def test_snippets_escape_source_markup(client, db_engine, library_users, search_epub):
    upload(
        client,
        library_users[0],
        search_epub(
            chapters=[
                "<p>Runs &amp; &lt;img src=x onerror=alert(1)&gt; "
                "&lt;mark&gt;evil&lt;/mark&gt;.</p>"
            ]
        ),
    )
    sweep(client, db_engine)
    hit = query(client, library_users[0])["hits"][0]
    assert "<mark>Runs</mark>" in hit["snippet"]
    assert "<img" not in hit["snippet"]
    assert "&lt;img" in hit["snippet"]
    assert "&lt;mark&gt;evil&lt;/mark&gt;" in hit["snippet"]
    assert hit["locator"]["text"]["highlight"] == "Runs"


def test_search_gin_plan_and_blob_cascade(db_engine):
    # Enough selective chunks that the planner naturally chooses GIN, without
    # forcing enable_seqscan off. EXPLAIN the actual endpoint query.
    with Session(db_engine) as session:
        session.add(Blob(sha256="a" * 64, size=0, media_type="application/epub+zip"))
        tenant = Tenant(name="plan", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        book = Book(tenant_id=tenant.id, rev=1, title="Plan", sort_title="Plan")
        session.add(book)
        session.flush()
        file = BookFile(
            tenant_id=tenant.id,
            book_id=book.id,
            role="epub",
            blob_sha256="a" * 64,
            filename="plan.epub",
            index_state="ready",
        )
        session.add(file)
        session.flush()
        connection = session.connection()
        connection.execute(
            text("""
            INSERT INTO book_text
                (blob_sha256, seq, spine_index, href, char_start, text)
            SELECT :sha, i, 0, 'chapter.xhtml', i * 100,
                   CASE WHEN i = 1 THEN 'uniqueneedle runs' ELSE 'ordinary garden' END
            FROM generate_series(1, 10000) i
        """),
            {"sha": "a" * 64},
        )
        connection.execute(text("SELECT gin_clean_pending_list('ix_book_text_tsv')"))
        connection.execute(text("ANALYZE book_text"))
        plan = (
            connection.execute(
                text("EXPLAIN " + SEARCH_SQL.format(book_filter="", cursor_filter="")),
                {
                    "q": "uniqueneedle",
                    "tenant_id": tenant.id,
                    "limit": 21,
                    "headline_options": (
                        "HighlightAll=true, StartSel=\x01, StopSel=\x02"
                    ),
                },
            )
            .scalars()
            .all()
        )
        assert any("ix_book_text_tsv" in line for line in plan), "\n".join(plan)
        rows = connection.execute(
            text(SEARCH_SQL.format(book_filter="", cursor_filter="")),
            dict(
                q="uniqueneedle",
                tenant_id=tenant.id,
                limit=21,
                headline_options="HighlightAll=true, StartSel=\x01, StopSel=\x02",
            ),
        ).all()
        assert len(rows) == 1 and rows[0].book_id == book.id
        session.delete(file)
        session.flush()
        connection.execute(delete(Blob).where(Blob.sha256 == "a" * 64))
        assert connection.scalar(select(func.count()).select_from(BookText)) == 0


def test_non_utf8_chapter_is_skipped_and_the_rest_indexed(
    client, db_engine, library_users, search_epub, tmp_path, caplog
):
    import logging

    data = search_epub(
        chapters=["<p>Runs fine.</p>", "<p>placeholder</p>", "<p>Jumps too.</p>"],
        raw={1: b"<html><body><p>caf\xe9 broken latin1 \xff\xfe</p></body></html>"},
    )
    path = tmp_path / "book.epub"
    path.write_bytes(data)
    with caplog.at_level(logging.WARNING, logger="booksync.epub.text"):
        chunks = list(extract_text(path))
    assert [c.spine_index for c in chunks] == [0, 2]
    assert "Text/1.xhtml" in caplog.text
    book = upload(client, library_users[0], data)
    sweep(client, db_engine)
    got = client.get(f"/v1/books/{book['id']}", headers=library_users[0].headers)
    assert got.json()["search_index"] == "ready"
    assert query(client, library_users[0], "jumps")["hits"]


def test_late_decode_failure_leaves_no_partial_chapter(
    client, db_engine, library_users, search_epub, tmp_path
):
    from booksync.epub.safezip import CHUNK_SIZE

    para = b"<p>" + b"alpha beta gamma. " * 40 + b"</p>"
    body = para * (3 * CHUNK_SIZE // len(para) + 1)
    assert len(body) > 2 * CHUNK_SIZE
    raw = b"<html><body>" + body + b"<p>bad \xff\xfe tail</p></body></html>"
    data = search_epub(
        chapters=["<p>Runs fine.</p>", "<p>placeholder</p>", "<p>Jumps too.</p>"],
        raw={1: raw},
    )
    path = tmp_path / "book.epub"
    path.write_bytes(data)
    chunks = list(extract_text(path))
    assert [c.spine_index for c in chunks] == [0, 2]
    book = upload(client, library_users[0], data)
    sweep(client, db_engine)
    with db_engine.connect() as conn:
        spines = set(
            conn.execute(text("select distinct spine_index from book_text")).scalars()
        )
    assert spines == {0, 2}
    assert query(client, library_users[0], "jumps")["hits"]
    assert not query(client, library_users[0], "alpha")["hits"]
    assert book["id"]
