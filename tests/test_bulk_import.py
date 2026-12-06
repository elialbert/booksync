"""Unit and Postgres integration tests for metadata cleanup and bulk import."""

from __future__ import annotations

import json
import struct
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest
from epub_builders import OPF_PATH, opf
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.users import create_user
from booksync.cli import main
from booksync.epub.metadata import EpubMetadata
from booksync.library import bulk_import as bulk_import_module
from booksync.library.bulk_import import (
    Candidate,
    extract_mobi_metadata,
    plan_dedupe,
    select_winner,
)
from booksync.library.cleanup import (
    clean_author,
    clean_author_name,
    clean_metadata,
    clean_title,
    dedupe_key,
    parse_filename,
)
from booksync.models import Book, BookFile, SyncState

KINDLE_MINIMAL = bytes(60) + b"BOOKMOBI" + b"synthetic minimal kindle bytes"


def _make_mobi_with_exth(
    *,
    title: str = "",
    authors: list[str] | None = None,
    isbn: str | None = None,
    payload_pad: bytes = b"",
) -> bytes:
    """Build a minimal synthetic PalmDB/MOBI/EXTH header for unit tests."""
    exth_records = bytearray()
    for author in authors or []:
        raw = author.encode("utf-8")
        exth_records += struct.pack(">II", 100, 8 + len(raw)) + raw
    if isbn:
        raw = isbn.encode("utf-8")
        exth_records += struct.pack(">II", 104, 8 + len(raw)) + raw
    if title:
        raw = title.encode("utf-8")
        exth_records += struct.pack(">II", 503, 8 + len(raw)) + raw
    exth_count = len(authors or []) + (1 if isbn else 0) + (1 if title else 0)
    exth = (
        b"EXTH"
        + struct.pack(">II", 12 + len(exth_records), exth_count)
        + bytes(exth_records)
    )
    mobi_len = 232
    rec0 = bytearray(16 + mobi_len)
    rec0[16:20] = b"MOBI"
    struct.pack_into(">I", rec0, 20, mobi_len)
    struct.pack_into(">I", rec0, 28, 65001)  # UTF-8
    struct.pack_into(">I", rec0, 128, 0x40)  # EXTH flag
    rec0 += exth
    rec0_offset = 78 + 8
    header = bytearray(78)
    header[60:68] = b"BOOKMOBI"
    struct.pack_into(">H", header, 76, 1)
    rec_table = struct.pack(">II", rec0_offset, 0)
    return bytes(header) + rec_table + bytes(rec0) + payload_pad


# ---------------------------------------------------------------------------
# Unit tests: metadata cleanup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Underworld (z-lib.org)", "Underworld"),
        ("Underworld [z-lib.org]", "Underworld"),
        ("Underworld (z-lib)", "Underworld"),
        ("Underworld - libgen.li", "Underworld"),
        ("Underworld - libgen", "Underworld"),
        ("Underworld (libgen.li)", "Underworld"),
        ("[] Focusing", "Focusing"),
        ("[] [] Focusing (z-lib.org) - libgen.li", "Focusing"),
        ("Main Title _ Subtitle", "Main Title: Subtitle"),
        ("Main Title_ Subtitle", "Main Title: Subtitle"),
        ("Main   _   Subtitle   (z-lib.org)", "Main: Subtitle"),
        ("snake_case_identifier", "snake_case_identifier"),
        ("Cafe\u0301 _ Histoire (z-lib.org)", "Café: Histoire"),
        ("Война и мир (z-lib.org)", "Война и мир"),
        ("  The   Tiny\n  Book  ", "The Tiny Book"),
        ("  (z-lib.org)  ", None),
        (None, None),
    ],
)
def test_clean_title(raw: str | None, expected: str | None) -> None:
    assert clean_title(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            {"name": "Delillo, Don"},
            {"name": "Don Delillo", "sort_name": "Delillo, Don"},
        ),
        (
            {"name": "Gendlin, Eugene T"},
            {"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"},
        ),
        (
            {"name": "Don DeLillo [DeLillo, Don]"},
            {"name": "Don DeLillo"},
        ),
        (
            {"name": "Delillo, Don [Delillo, Don]"},
            {"name": "Don Delillo", "sort_name": "Delillo, Don"},
        ),
        (
            {"name": "Ada Writer", "sort_name": "Writer, Ada", "role": "aut"},
            {"name": "Ada Writer", "sort_name": "Writer, Ada", "role": "aut"},
        ),
        (
            {"name": "Martin Luther King, Jr."},
            {"name": "Martin Luther King, Jr."},
        ),
        (
            {"name": "Smith, John, Jr."},
            {"name": "John Smith, Jr.", "sort_name": "Smith, John, Jr."},
        ),
        (
            {"name": "O'Reilly Media, Inc."},
            {"name": "O'Reilly Media, Inc."},
        ),
        (
            {"name": "Толстой, Лев"},
            {"name": "Лев Толстой", "sort_name": "Толстой, Лев"},
        ),
        (
            {"name": "Pe\u0301rez, Juan"},
            {"name": "Juan Pérez", "sort_name": "Pérez, Juan"},
        ),
        ({"name": "   "}, None),
    ],
)
def test_clean_author(raw: dict, expected: dict | None) -> None:
    assert clean_author(raw) == expected


def test_clean_author_name_strips_leading_empty_brackets() -> None:
    assert clean_author_name("[] Gendlin, Eugene T") == (
        "Eugene T Gendlin",
        "Gendlin, Eugene T",
    )


@pytest.mark.parametrize(
    ("filename", "expected_title", "expected_authors"),
    [
        (
            "Underworld by Delillo, Don (z-lib.org).mobi",
            "Underworld",
            [{"name": "Don Delillo", "sort_name": "Delillo, Don"}],
        ),
        (
            "Underworld by Don Delillo (z-lib.org).mobi",
            "Underworld",
            [{"name": "Don Delillo"}],
        ),
        (
            "[] Gendlin, Eugene T - Focusing (1981, Bantam).epub",
            "Focusing",
            [{"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"}],
        ),
        (
            "Gendlin, Eugene T - Focusing _ A Method (1981, Bantam) - libgen.li.epub",
            "Focusing: A Method",
            [{"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"}],
        ),
        (
            "Stand by Me by Stephen King (z-lib.org).epub",
            "Stand by Me",
            [{"name": "Stephen King"}],
        ),
        (
            "Cafe\u0301 by Pe\u0301rez, Juan (z-lib.org).epub",
            "Café",
            [{"name": "Juan Pérez", "sort_name": "Pérez, Juan"}],
        ),
        (
            "Толстой, Лев - Война и мир (1869, Русский вестник).epub",
            "Война и мир",
            [{"name": "Лев Толстой", "sort_name": "Толстой, Лев"}],
        ),
    ],
)
def test_parse_filename(
    filename: str, expected_title: str, expected_authors: list[dict]
) -> None:
    assert parse_filename(filename) == (expected_title, expected_authors)


def test_clean_metadata_fallback_and_preserves_series() -> None:
    # Missing title falls back to filename; series stays untouched.
    meta = EpubMetadata(
        title=None,
        authors=[],
        series="My Series",
        series_index=Decimal("2"),
    )
    cleaned = clean_metadata(
        meta, filename="[] Gendlin, Eugene T - Focusing (1981, Bantam).epub"
    )
    assert cleaned.title == "Focusing"
    assert cleaned.authors == [
        {"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"}
    ]
    assert cleaned.series == "My Series"
    assert cleaned.series_index == Decimal("2")

    # Title equal to filename stem also falls back to filename parsing.
    stem = "Underworld by Delillo, Don (z-lib.org)"
    meta2 = EpubMetadata(title=stem, sort_title=stem, authors=[])
    cleaned2 = clean_metadata(meta2, filename=f"{stem}.mobi")
    assert cleaned2.title == "Underworld"
    assert cleaned2.sort_title is None
    assert cleaned2.authors == [{"name": "Don Delillo", "sort_name": "Delillo, Don"}]

    # Does not invent a series when absent.
    assert cleaned2.series is None
    assert cleaned2.series_index is None


def test_dedupe_key_matches_real_world_duplicate_pairs() -> None:
    t1, a1 = parse_filename("Underworld by Delillo, Don (z-lib.org).mobi")
    t2, a2 = parse_filename("Underworld by Don Delillo (z-lib.org).mobi")
    assert dedupe_key(t1, a1) == dedupe_key(t2, a2) == ("underworld", "delillo")

    t3, a3 = parse_filename("[] Gendlin, Eugene T - Focusing (1981, Bantam).epub")
    assert (
        dedupe_key("Focusing", [{"name": "Eugene T Gendlin"}])
        == dedupe_key(t3, a3)
        == ("focusing", "gendlin")
    )

    # NFD vs NFC vs ASCII accents and Cyrillic.
    assert dedupe_key("Cafe\u0301", [{"name": "Pe\u0301rez, Juan"}]) == dedupe_key(
        "Café", [{"name": "Juan Perez"}]
    )
    assert dedupe_key("Война и мир", [{"name": "Толстой, Лев"}]) == dedupe_key(
        "Война и мир", [{"name": "Лев Толстой"}]
    )


def test_extract_mobi_metadata(tmp_path: Path) -> None:
    minimal = tmp_path / "minimal.mobi"
    minimal.write_bytes(KINDLE_MINIMAL)
    assert extract_mobi_metadata(minimal) == EpubMetadata()

    rich = tmp_path / "rich.mobi"
    rich.write_bytes(
        _make_mobi_with_exth(
            title="Underworld (z-lib.org)",
            authors=["Delillo, Don"],
            isbn="9780684848150",
        )
    )
    raw = extract_mobi_metadata(rich)
    assert raw.title == "Underworld (z-lib.org)"
    assert raw.authors == [{"name": "Delillo, Don"}]
    assert raw.identifiers == [{"scheme": "isbn", "value": "9780684848150"}]
    cleaned = clean_metadata(raw, filename="rich.mobi")
    assert cleaned.title == "Underworld"
    assert cleaned.authors == [{"name": "Don Delillo", "sort_name": "Delillo, Don"}]


# ---------------------------------------------------------------------------
# Unit tests: dedupe grouping and winner preference
# ---------------------------------------------------------------------------


def _cand(
    rel_path: str,
    *,
    fmt: str = "epub",
    size: int = 1000,
    sha256: str | None = None,
    title: str = "Underworld",
    authors: list[dict] | None = None,
    has_isbn: bool = False,
) -> Candidate:
    authors_list = authors if authors is not None else [{"name": "Don DeLillo"}]
    digest = sha256 or (f"{abs(hash(rel_path)):064x}"[:64])
    return Candidate(
        path=Path(rel_path),
        rel_path=rel_path,
        format=fmt,  # type: ignore[arg-type]
        size=size,
        sha256=digest,
        title=title,
        authors=authors_list,
        has_isbn=has_isbn,
        key=dedupe_key(title, authors_list),
    )


def test_select_winner_priority_epub_isbn_size() -> None:
    kindle_big_isbn = _cand("a.mobi", fmt="kindle", has_isbn=True, size=999_999)
    epub_small_no_isbn = _cand("b.epub", fmt="epub", has_isbn=False, size=100)
    assert select_winner([kindle_big_isbn, epub_small_no_isbn]) is epub_small_no_isbn

    epub_isbn = _cand("c.epub", fmt="epub", has_isbn=True, size=100)
    epub_bigger = _cand("d.epub", fmt="epub", has_isbn=False, size=5000)
    assert select_winner([epub_bigger, epub_isbn]) is epub_isbn

    epub_large = _cand("e.epub", fmt="epub", has_isbn=True, size=9000)
    assert select_winner([epub_isbn, epub_large]) is epub_large


def test_plan_dedupe_batch_and_library() -> None:
    same_sha = "a" * 64
    c1 = _cand("dir1/underworld.epub", sha256=same_sha, size=2000)
    c2 = _cand("dir2/underworld-copy.epub", sha256=same_sha, size=2000)
    c3 = _cand("dir3/underworld.mobi", fmt="kindle", sha256="b" * 64, size=5000)
    c4 = _cand(
        "existing.epub",
        sha256="c" * 64,
        title="Focusing",
        authors=[{"name": "Eugene T Gendlin"}],
    )
    plan = plan_dedupe(
        [c1, c2, c3, c4],
        existing_sha256s=set(),
        existing_keys={("focusing", "gendlin")},
    )
    assert [c.rel_path for c in plan.to_import] == ["dir1/underworld.epub"]
    assert "dir2/underworld-copy.epub" in plan.duplicates
    assert "dir3/underworld.mobi" in plan.duplicates
    assert plan.duplicates["existing.epub"] == "already in library"
    assert len(plan.groups) == 2
    assert {g.kind for g in plan.groups} == {"sha256", "metadata"}
    assert all(g.winner.rel_path == "dir1/underworld.epub" for g in plan.groups)


# ---------------------------------------------------------------------------
# Postgres integration tests: HTTP upload cleanup + CLI bulk import
# ---------------------------------------------------------------------------


def test_http_upload_applies_metadata_cleanup(client, library_users, epub_factory):
    user = library_users[0]
    epub_bytes = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>[] Focusing _ A Guide (z-lib.org)</dc:title>"
                "<dc:creator>Gendlin, Eugene T [Gendlin, Eugene T]</dc:creator>"
                '<meta name="calibre:series" content="Bodywork"/>'
                '<meta name="calibre:series_index" content="1"/>'
            )
        }
    )
    response = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("focusing.epub", epub_bytes, "application/epub+zip")},
    )
    assert response.status_code == 201, response.text
    book = response.json()["book"]
    assert book["title"] == "Focusing: A Guide"
    assert book["authors"] == [
        {"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"}
    ]
    assert book["series"] == "Bodywork"
    assert book["series_index"] == 1.0

    # Missing embedded title falls back to filename parsing.
    no_title = epub_factory(None)
    response2 = client.post(
        "/v1/books",
        headers=user.headers,
        files={
            "file": (
                "Underworld by Delillo, Don (z-lib.org).epub",
                no_title,
                "application/epub+zip",
            )
        },
    )
    assert response2.status_code == 201, response2.text
    book2 = response2.json()["book"]
    assert book2["title"] == "Underworld"
    assert book2["authors"] == [{"name": "Don Delillo", "sort_name": "Delillo, Don"}]


class _StubConverter:
    def __init__(self, converted_bytes: bytes):
        self.converted_bytes = converted_bytes
        self.calls: list[Path] = []

    def convert(self, source: Path, output) -> None:
        self.calls.append(source)
        assert source.read_bytes()[60:68] == b"BOOKMOBI"
        output.write(self.converted_bytes)


@pytest.fixture
def cli_env(db_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv(
        "BOOKSYNC_DATABASE_URL", db_engine.url.render_as_string(hide_password=False)
    )
    monkeypatch.setenv("BOOKSYNC_DATA_DIR", str(data_dir))
    return data_dir


def test_cli_bulk_import_dry_run_import_and_idempotent_rerun(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Session(db_engine) as session:
        user = create_user(session, "eli@example.com", "password")
        other_user = create_user(session, "other@example.com", "password")
        session.commit()
        user_tenant_id = user.tenant_id
        other_tenant_id = other_user.tenant_id

    import_dir = tmp_path / "books"
    sub_dir = import_dir / "nested"
    sub_dir.mkdir(parents=True)

    # 1. Native EPUB (Focusing without ISBN, smaller) vs duplicate EPUB with ISBN.
    focusing_no_isbn = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Focusing</dc:title><dc:creator>Eugene T Gendlin</dc:creator>"
            )
        }
    )
    focusing_with_isbn = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>[] Focusing (z-lib.org)</dc:title>"
                "<dc:creator>Gendlin, Eugene T</dc:creator>"
                '<dc:identifier opf:scheme="ISBN">9780553278330</dc:identifier>'
            )
        }
    )
    (import_dir / "Focusing - Eugene T Gendlin.epub").write_bytes(focusing_no_isbn)
    (sub_dir / "[] Gendlin, Eugene T - Focusing (1981, Bantam).epub").write_bytes(
        focusing_with_isbn
    )
    # Byte-identical duplicate of the winning EPUB under another name.
    (sub_dir / "focusing-exact-copy.epub").write_bytes(focusing_with_isbn)

    # 2. Non-ASCII filenames: NFD-decomposed é and Cyrillic.
    nfd_epub = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Cafe\u0301 _ Histoire (z-lib.org)</dc:title>"
                "<dc:creator>Pe\u0301rez, Juan</dc:creator>"
            )
        }
    )
    (import_dir / "Cafe\u0301.epub").write_bytes(nfd_epub)

    cyrillic_epub = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Война и мир</dc:title><dc:creator>Толстой, Лев</dc:creator>"
            )
        }
    )
    (import_dir / "Война и мир.epub").write_bytes(cyrillic_epub)

    # 3. Kindle MOBI pair: two different MOBI files for Underworld -> larger/ISBN wins,
    #    converted once through the stubbed converter.
    mobi_small = _make_mobi_with_exth(
        title="Underworld", authors=["Don Delillo"], payload_pad=b"x" * 10
    )
    mobi_isbn = _make_mobi_with_exth(
        title="Underworld (z-lib.org)",
        authors=["Delillo, Don"],
        isbn="9780684848150",
        payload_pad=b"y" * 20,
    )
    (import_dir / "Underworld by Don Delillo (z-lib.org).mobi").write_bytes(mobi_small)
    (import_dir / "Underworld by Delillo, Don (z-lib.org).mobi").write_bytes(mobi_isbn)

    converted_underworld = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Underworld (z-lib.org)</dc:title>"
                "<dc:creator>Delillo, Don</dc:creator>"
            )
        }
    )
    stub = _StubConverter(converted_underworld)
    monkeypatch.setattr(bulk_import_module, "SocketConverter", lambda _settings: stub)

    # 4. Junk files (plain text + non-EPUB zip) -> skipped.
    (import_dir / "readme.txt").write_text("not a book", encoding="utf-8")
    non_epub_zip = import_dir / "notes.zip"
    with ZipFile(non_epub_zip, "w") as archive:
        archive.writestr("hello.txt", b"just a zip")

    # 5. Corrupt EPUB (valid zip with broken OPF) -> failed without aborting batch.
    corrupt_path = import_dir / "corrupt.epub"
    corrupt_path.write_bytes(epub_factory(overrides={OPF_PATH: b"<broken"}))

    # --- Dry run ---
    dry_report = tmp_path / "dry-report.json"
    dry_code = main(
        [
            "books",
            "import",
            str(import_dir),
            "--user",
            "eli@example.com",
            "--dry-run",
            "--report",
            str(dry_report),
        ]
    )
    dry_out = capsys.readouterr().out
    assert dry_code == 1  # corrupt.epub failed validation
    assert "Dry run summary:" in dry_out
    assert "Duplicate groups" in dry_out
    assert "WINNER:" in dry_out
    assert stub.calls == []
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 0

    dry_data = json.loads(dry_report.read_text(encoding="utf-8"))
    assert dry_data["dry_run"] is True
    assert dry_data["summary"] == {
        "total": 10,
        "imported": 4,
        "converted": 1,
        "duplicate": 3,
        "skipped": 2,
        "failed": 1,
    }
    assert len(dry_data["groups"]) == 3  # sha256 + Focusing + Underworld
    assert dry_data["failures"] == [
        {"path": "corrupt.epub", "reason": "EPUB validation failed."}
    ]

    # --- Real import (corrupt file present: does not abort batch) ---
    md_report = tmp_path / "import-report.md"
    code = main(
        [
            "books",
            "import",
            str(import_dir),
            "--user",
            "eli@example.com",
            "--report",
            str(md_report),
        ]
    )
    out = capsys.readouterr().out
    assert code == 1  # corrupt.epub failed; all valid books still imported
    assert "Summary: 4 imported (1 converted), 3 duplicate, 2 skipped, 1 failed." in out
    assert len(stub.calls) == 1  # only the winning MOBI was converted!
    report_text = md_report.read_text(encoding="utf-8")
    assert "WINNER:" in report_text
    assert "corrupt.epub" in report_text

    with Session(db_engine) as session:
        books = session.scalars(
            select(Book).where(Book.tenant_id == user_tenant_id)
        ).all()
        assert len(books) == 4
        by_title = {book.title: book for book in books}
        assert set(by_title) == {
            "Focusing",
            "Café: Histoire",
            "Война и мир",
            "Underworld",
        }
        assert by_title["Focusing"].authors == [
            {"name": "Eugene T Gendlin", "sort_name": "Gendlin, Eugene T"}
        ]
        assert by_title["Focusing"].identifiers == [
            {"scheme": "isbn", "value": "9780553278330"}
        ]
        assert by_title["Café: Histoire"].authors == [
            {"name": "Juan Pérez", "sort_name": "Pérez, Juan"}
        ]
        assert by_title["Война и мир"].authors == [
            {"name": "Лев Толстой", "sort_name": "Толстой, Лев"}
        ]
        assert by_title["Underworld"].authors == [
            {"name": "Don Delillo", "sort_name": "Delillo, Don"}
        ]
        underworld_roles = {
            f.role
            for f in session.scalars(
                select(BookFile).where(BookFile.book_id == by_title["Underworld"].id)
            ).all()
        }
        assert underworld_roles == {"epub", "original"}
        rev_after_first_import = session.get(SyncState, 1).head_rev

    # --- Remove corrupt file and re-run: completely idempotent, exit 0 ---
    corrupt_path.unlink()
    rerun_code = main(["books", "import", str(import_dir), "--user", "eli@example.com"])
    rerun_out = capsys.readouterr().out
    assert rerun_code == 0
    assert (
        "Summary: 0 imported (0 converted), 7 duplicate, 2 skipped, 0 failed."
        in rerun_out
    )
    assert len(stub.calls) == 1  # converter was NOT called again on re-run!
    with Session(db_engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Book)
                .where(Book.tenant_id == user_tenant_id)
            )
            == 4
        )
        assert session.get(SyncState, 1).head_rev == rev_after_first_import

    # --- Tenant isolation: another tenant can import the same folder ---
    other_code = main(
        ["books", "import", str(import_dir), "--user", "other@example.com"]
    )
    capsys.readouterr()
    assert other_code == 0
    with Session(db_engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Book)
                .where(Book.tenant_id == other_tenant_id)
            )
            == 4
        )


def test_cli_bulk_import_errors(
    db_engine: Engine,
    cli_env: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["books", "import", str(tmp_path / "missing"), "--user", "eli"]) == 1
    assert "Directory not found" in capsys.readouterr().err

    assert main(["books", "import", str(tmp_path), "--user", "nobody"]) == 1
    assert "User not found" in capsys.readouterr().err
