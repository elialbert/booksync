"""Unit and Postgres integration tests for metadata cleanup and bulk import."""

from __future__ import annotations

import json
import os
import struct
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import pytest
from epub_builders import OPF_PATH, opf
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.users import create_user
from booksync.cli import main
from booksync.converter import ConverterUnavailable, conversion_failed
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
from booksync.library.upload import UnsafePathError, import_local_file
from booksync.models import Book, BookFile, SyncState
from booksync.storage import BlobStore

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


def test_clean_metadata_preserves_valid_titles_and_plain_stem_fallback() -> None:
    # Real metadata matching its filename must never be truncated.
    stand_by_me = clean_metadata(
        EpubMetadata(title="Stand by Me", authors=[{"name": "Stephen King"}]),
        filename="Stand by Me.epub",
    )
    assert stand_by_me.title == "Stand by Me"
    assert stand_by_me.authors == [{"name": "Stephen King"}]

    # Even without an author, a clean title without raw-filename cues stays intact.
    stand_by_me_no_author = clean_metadata(
        EpubMetadata(title="Stand by Me", authors=[]),
        filename="Stand by Me.epub",
    )
    assert stand_by_me_no_author.title == "Stand by Me"
    assert stand_by_me_no_author.authors == []

    title_subtitle_with_author = clean_metadata(
        EpubMetadata(title="Title - Subtitle", authors=[{"name": "Ada Writer"}]),
        filename="Title - Subtitle.epub",
    )
    assert title_subtitle_with_author.title == "Title - Subtitle"
    assert title_subtitle_with_author.authors == [{"name": "Ada Writer"}]

    title_subtitle_no_author = clean_metadata(
        EpubMetadata(title="Title - Subtitle", authors=[]),
        filename="Title - Subtitle.epub",
    )
    assert title_subtitle_no_author.title == "Title - Subtitle"
    assert title_subtitle_no_author.authors == []

    # Missing title with an extracted author preserves the full stem if filename
    # parsing yields a conflicting author, and uses parsed title when it matches.
    missing_title_conflict = clean_metadata(
        EpubMetadata(title=None, authors=[{"name": "Stephen King"}]),
        filename="Stand by Me.epub",
    )
    assert missing_title_conflict.title == "Stand by Me"
    assert missing_title_conflict.authors == [{"name": "Stephen King"}]

    missing_title_matching_author = clean_metadata(
        EpubMetadata(title=None, authors=[{"name": "Stephen King"}]),
        filename="Stephen King - Stand by Me.epub",
    )
    assert missing_title_matching_author.title == "Stand by Me"
    assert missing_title_matching_author.authors == [{"name": "Stephen King"}]

    # Missing title with a plain filename falls back to the cleaned stem ("My Book",
    # not None / "My Book.epub") so storage matches the scan dedupe key.
    plain_missing = clean_metadata(
        EpubMetadata(title=None, authors=[]),
        filename="My Book.epub",
    )
    assert plain_missing.title == "My Book"
    assert plain_missing.authors == []

    # Raw filename title that literally includes the extension still parses when no
    # author is present.
    raw_ext_title = clean_metadata(
        EpubMetadata(title="Stephen King - Stand by Me.epub", authors=[]),
        filename="Stephen King - Stand by Me.epub",
    )
    assert raw_ext_title.title == "Stand by Me"
    assert raw_ext_title.authors == [{"name": "Stephen King"}]

    # Removing junk tokens from an embedded title must NOT trigger filename-style
    # Title/Author splitting when there is no embedded author.
    stand_by_me_zlib = clean_metadata(
        EpubMetadata(title="Stand by Me (z-lib.org)", authors=[]),
        filename="Stand by Me (z-lib.org).epub",
    )
    assert stand_by_me_zlib.title == "Stand by Me"
    assert stand_by_me_zlib.authors == []

    subtitle_zlib = clean_metadata(
        EpubMetadata(title="Title - Subtitle (z-lib.org)", authors=[]),
        filename="Title - Subtitle (z-lib.org).epub",
    )
    assert subtitle_zlib.title == "Title - Subtitle"
    assert subtitle_zlib.authors == []

    libgen_title = clean_metadata(
        EpubMetadata(title="Stand by Me - libgen.li", authors=[]),
        filename="Stand by Me - libgen.li.epub",
    )
    assert libgen_title.title == "Stand by Me"
    assert libgen_title.authors == []

    bracket_title = clean_metadata(
        EpubMetadata(title="[] Stand by Me", authors=[]),
        filename="[] Stand by Me.epub",
    )
    assert bracket_title.title == "Stand by Me"
    assert bracket_title.authors == []

    year_title = clean_metadata(
        EpubMetadata(title="Stand by Me (1986)", authors=[]),
        filename="Stand by Me (1986).epub",
    )
    assert year_title.title == "Stand by Me (1986)"
    assert year_title.authors == []

    # A junk-only embedded title becomes empty and still falls back to filename parsing.
    junk_only_title = clean_metadata(
        EpubMetadata(title="(z-lib.org)", authors=[]),
        filename="Stephen King - Stand by Me.epub",
    )
    assert junk_only_title.title == "Stand by Me"
    assert junk_only_title.authors == [{"name": "Stephen King"}]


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

    def repair(self, source: Path, output) -> None:
        raise conversion_failed("Calibre conversion failed.")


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
    monkeypatch.setattr(
        bulk_import_module, "SocketConverter", lambda _settings, **_: stub
    )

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
        "repaired": 0,
        "duplicate": 3,
        "skipped": 2,
        "failed": 1,
    }
    assert len(dry_data["groups"]) == 3  # sha256 + Focusing + Underworld
    [failure] = dry_data["failures"]
    assert failure["path"] == "corrupt.epub"
    assert failure["reason"].startswith("EPUB validation failed: OPF package: ")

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


def test_http_upload_preserves_valid_titles_matching_filename(
    client, library_users, epub_factory
) -> None:
    user = library_users[0]
    stand_by_me = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Stand by Me</dc:title><dc:creator>Stephen King</dc:creator>"
            )
        }
    )
    r1 = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("Stand by Me.epub", stand_by_me, "application/epub+zip")},
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["book"]["title"] == "Stand by Me"
    assert r1.json()["book"]["authors"] == [{"name": "Stephen King"}]

    subtitle_with_author = epub_factory(
        overrides={
            OPF_PATH: opf(
                "<dc:title>Title - Subtitle</dc:title>"
                "<dc:creator>Ada Writer</dc:creator>"
            )
        }
    )
    r2 = client.post(
        "/v1/books",
        headers=user.headers,
        files={
            "file": (
                "Title - Subtitle.epub",
                subtitle_with_author,
                "application/epub+zip",
            )
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["book"]["title"] == "Title - Subtitle"
    assert r2.json()["book"]["authors"] == [{"name": "Ada Writer"}]

    subtitle_no_author = epub_factory("Title - Subtitle")
    r3 = client.post(
        "/v1/books",
        headers=user.headers,
        files={
            "file": (
                "Title - Subtitle.epub",
                subtitle_no_author,
                "application/epub+zip",
            )
        },
    )
    assert r3.status_code == 201, r3.text
    assert r3.json()["book"]["title"] == "Title - Subtitle"
    assert r3.json()["book"]["authors"] == []

    stand_by_me_zlib = epub_factory("Stand by Me (z-lib.org)")
    r4 = client.post(
        "/v1/books",
        headers=user.headers,
        files={
            "file": (
                "Stand by Me (z-lib.org).epub",
                stand_by_me_zlib,
                "application/epub+zip",
            )
        },
    )
    assert r4.status_code == 201, r4.text
    assert r4.json()["book"]["title"] == "Stand by Me"
    assert r4.json()["book"]["authors"] == []


def test_missing_title_fallback_dedupes_against_library(
    client,
    db_engine: Engine,
    library_users,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    user = library_users[0]
    with Session(db_engine) as session:
        from booksync.models import User

        username = session.get(User, user.user_id).username

    # First copy uploaded via HTTP without an embedded <dc:title>.
    first_copy = epub_factory(
        None,
        overrides={
            "OEBPS/chapter.xhtml": (
                b'<html xmlns="http://www.w3.org/1999/xhtml">'
                b"<body><p>First copy bytes.</p></body></html>"
            )
        },
    )
    upload = client.post(
        "/v1/books",
        headers=user.headers,
        files={"file": ("My Book.epub", first_copy, "application/epub+zip")},
    )
    assert upload.status_code == 201, upload.text
    book = upload.json()["book"]
    assert book["title"] == "My Book"
    assert book["sort_title"] == "My Book"

    # Different-byte copy of the same titleless book in a bulk import directory
    # must match the stored library key and be reported as a duplicate.
    import_dir = tmp_path / "books"
    import_dir.mkdir()
    second_copy = epub_factory(
        None,
        overrides={
            "OEBPS/chapter.xhtml": (
                b'<html xmlns="http://www.w3.org/1999/xhtml">'
                b"<body><p>Different copy bytes.</p></body></html>"
            )
        },
    )
    assert first_copy != second_copy
    (import_dir / "My Book.epub").write_bytes(second_copy)

    report = tmp_path / "dedupe-report.json"
    code = main(
        [
            "books",
            "import",
            str(import_dir),
            "--user",
            username,
            "--report",
            str(report),
        ]
    )
    capsys.readouterr()
    assert code == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["summary"]["imported"] == 0
    assert data["summary"]["duplicate"] == 1
    assert data["files"][0]["status"] == "duplicate"
    assert data["files"][0]["reason"] == "already in library"
    with Session(db_engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Book)
                .where(Book.tenant_id == user.tenant_id)
            )
            == 1
        )


def test_bulk_import_skips_symlinks_and_outside_paths(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Session(db_engine) as session:
        user = create_user(session, "eli@example.com", "password")
        session.commit()
        user_id = user.id
        tenant_id = user.tenant_id

    outside_dir = tmp_path / "outside"
    outside_sub = outside_dir / "sub"
    outside_sub.mkdir(parents=True)
    secret_epub = outside_dir / "secret.epub"
    secret_epub.write_bytes(epub_factory("External Secret"))
    (outside_sub / "hidden.epub").write_bytes(epub_factory("Hidden Outside"))

    import_dir = tmp_path / "import_root"
    import_dir.mkdir()
    valid_epub = import_dir / "valid.epub"
    valid_epub.write_bytes(epub_factory("Valid Inside"))

    # File symlinks (external, internal, broken) and a directory symlink.
    (import_dir / "escape.epub").symlink_to(secret_epub)
    (import_dir / "internal-link.epub").symlink_to(valid_epub)
    (import_dir / "broken.epub").symlink_to(outside_dir / "missing.epub")
    (import_dir / "escape-dir").symlink_to(outside_dir)

    report = tmp_path / "symlink-report.json"
    code = main(
        [
            "books",
            "import",
            str(import_dir),
            "--user",
            "eli@example.com",
            "--report",
            str(report),
        ]
    )
    capsys.readouterr()
    assert code == 0

    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["summary"] == {
        "total": 5,
        "imported": 1,
        "converted": 0,
        "repaired": 0,
        "duplicate": 0,
        "skipped": 4,
        "failed": 0,
    }
    by_path = {entry["path"]: entry for entry in data["files"]}
    assert by_path["valid.epub"]["status"] == "imported"
    for link_name in ("escape.epub", "internal-link.epub", "broken.epub", "escape-dir"):
        assert by_path[link_name]["status"] == "skipped"
        assert by_path[link_name]["reason"] == "symlink"

    with Session(db_engine) as session:
        titles = session.scalars(
            select(Book.title).where(Book.tenant_id == tenant_id)
        ).all()
        assert titles == ["Valid Inside"]

    # Direct open/ingest protection rejects symlinks (including a symlinked root)
    # and paths outside root.
    symlink_root = tmp_path / "symlink_root"
    symlink_root.symlink_to(outside_dir)
    assert (
        main(
            [
                "books",
                "import",
                str(symlink_root),
                "--user",
                "eli@example.com",
            ]
        )
        == 1
    )
    assert "symlink" in capsys.readouterr().err

    store = BlobStore(cli_env)
    with Session(db_engine) as session:
        with pytest.raises(UnsafePathError):
            import_local_file(
                session,
                store,
                source_path=import_dir / "escape.epub",
                device_id=uuid4(),
                user_id=user_id,
            )
        with pytest.raises(UnsafePathError):
            import_local_file(
                session,
                store,
                source_path=import_dir / "escape-dir" / "secret.epub",
                root=import_dir,
                device_id=uuid4(),
                user_id=user_id,
            )
        with pytest.raises(UnsafePathError):
            import_local_file(
                session,
                store,
                source_path=import_dir / ".." / "outside" / "secret.epub",
                root=import_dir,
                device_id=uuid4(),
                user_id=user_id,
            )
        with pytest.raises(UnsafePathError):
            import_local_file(
                session,
                store,
                source_path=symlink_root / "secret.epub",
                root=symlink_root,
                device_id=uuid4(),
                user_id=user_id,
            )

    # TOCTOU (pre-open): swapping a discovered file for a symlink or FIFO before
    # snapshotting is blocked without hanging and never imports the external file.
    swap_dir = tmp_path / "toctou_root"
    swap_dir.mkdir()
    victim = swap_dir / "swapped.epub"
    victim.write_bytes(epub_factory("Swapped Candidate"))
    fifo_victim = swap_dir / "fifo-swapped.epub"
    fifo_victim.write_bytes(epub_factory("Fifo Candidate"))
    static_fifo = swap_dir / "static-pipe.epub"
    os.mkfifo(static_fifo)
    survivor = swap_dir / "survivor.epub"
    survivor.write_bytes(epub_factory("Survivor Book"))

    real_snapshot_file = bulk_import_module._snapshot_file

    def _swap_before_snapshot(rel_path: Path, **kwargs):
        if rel_path == Path("swapped.epub") and not victim.is_symlink():
            victim.unlink()
            victim.symlink_to(secret_epub)
        elif rel_path == Path("fifo-swapped.epub") and fifo_victim.is_file():
            fifo_victim.unlink()
            os.mkfifo(fifo_victim)
        return real_snapshot_file(rel_path, **kwargs)

    monkeypatch.setattr(bulk_import_module, "_snapshot_file", _swap_before_snapshot)
    toctou_report = tmp_path / "toctou-report.json"
    toctou_code = main(
        [
            "books",
            "import",
            str(swap_dir),
            "--user",
            "eli@example.com",
            "--report",
            str(toctou_report),
        ]
    )
    capsys.readouterr()
    assert toctou_code == 0
    toctou_data = json.loads(toctou_report.read_text(encoding="utf-8"))
    toctou_by_path = {entry["path"]: entry for entry in toctou_data["files"]}
    assert toctou_by_path["swapped.epub"]["status"] == "skipped"
    assert toctou_by_path["swapped.epub"]["reason"] == "symlink"
    assert toctou_by_path["fifo-swapped.epub"]["status"] == "skipped"
    assert toctou_by_path["fifo-swapped.epub"]["reason"] == "not a regular file"
    assert toctou_by_path["static-pipe.epub"]["status"] == "skipped"
    assert toctou_by_path["static-pipe.epub"]["reason"] == "not a regular file"
    assert toctou_by_path["survivor.epub"]["status"] == "imported"
    with Session(db_engine) as session:
        titles = set(
            session.scalars(select(Book.title).where(Book.tenant_id == tenant_id)).all()
        )
        assert titles == {"Valid Inside", "Survivor Book"}


def test_bulk_import_pins_root_fd_and_uses_single_open_snapshot(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Session(db_engine) as session:
        user = create_user(session, "eli@example.com", "password")
        session.commit()
        tenant_id = user.tenant_id

    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_book = outside_dir / "a-book.epub"
    outside_book.write_bytes(epub_factory("External Secret"))
    (outside_dir / "b-fifo-after-detect.epub").write_bytes(
        epub_factory("External Secret Two")
    )

    # 1. Replacing the import root with a symlink to `outside_dir` right after
    #    the root fd is pinned cannot redirect scan or ingest outside the pinned dir.
    #    And replacing a file with a symlink or FIFO *after* detection cannot
    #    affect validate_epub, extract_metadata, or ingest because they all run
    #    on the single-open snapshot.
    pinned_root = tmp_path / "pinned_root"
    pinned_root.mkdir()
    moved_root = tmp_path / "pinned_root_moved"
    (pinned_root / "a-book.epub").write_bytes(epub_factory("Original Inside"))
    (pinned_root / "b-fifo-after-detect.epub").write_bytes(
        epub_factory("Snapshotted Before Fifo")
    )

    real_walk = bulk_import_module._walk_dir_fd
    real_detect = bulk_import_module.detect_book_format
    real_validate = bulk_import_module.validate_epub
    real_extract = bulk_import_module.extract_metadata
    seen_scan_paths: list[Path] = []
    root_swapped = False
    detect_calls = 0

    def _walk_and_swap_root(root_fd: int):
        nonlocal root_swapped
        entries = real_walk(root_fd)
        if not root_swapped:
            pinned_root.rename(moved_root)
            pinned_root.symlink_to(outside_dir)
            root_swapped = True
        return entries

    def _detect_and_swap_leaf(path: Path, **kwargs):
        nonlocal detect_calls
        seen_scan_paths.append(path)
        result = real_detect(path, **kwargs)
        detect_calls += 1
        if detect_calls == 1:
            # Swap `a-book.epub` to an external symlink AFTER it was snapshotted
            # and detected; validate/extract/ingest must never reopen it.
            target = moved_root / "a-book.epub"
            target.unlink()
            target.symlink_to(outside_book)
        elif detect_calls == 2:
            # Swap `b-fifo-after-detect.epub` to a FIFO AFTER detection;
            # validate/extract/ingest must not hang or touch the original path.
            target = moved_root / "b-fifo-after-detect.epub"
            target.unlink()
            os.mkfifo(target)
        return result

    def _record_validate(path: Path, filename: str) -> str:
        seen_scan_paths.append(path)
        return real_validate(path, filename)

    def _record_extract(path: Path):
        seen_scan_paths.append(path)
        return real_extract(path)

    monkeypatch.setattr(bulk_import_module, "_walk_dir_fd", _walk_and_swap_root)
    monkeypatch.setattr(bulk_import_module, "detect_book_format", _detect_and_swap_leaf)
    monkeypatch.setattr(bulk_import_module, "validate_epub", _record_validate)
    monkeypatch.setattr(bulk_import_module, "extract_metadata", _record_extract)

    report = tmp_path / "pinned-report.json"
    code = main(
        [
            "books",
            "import",
            str(pinned_root),
            "--user",
            "eli@example.com",
            "--report",
            str(report),
        ]
    )
    capsys.readouterr()
    assert code == 0
    assert root_swapped
    assert detect_calls == 2
    # Every scan step ran on a snapshot inside data_dir/tmp, never the original path.
    assert seen_scan_paths
    assert all(path.is_relative_to(cli_env / "tmp") for path in seen_scan_paths)
    # Snapshot temp directory was cleaned up completely.
    assert list((cli_env / "tmp").iterdir()) == []

    with Session(db_engine) as session:
        titles = set(
            session.scalars(select(Book.title).where(Book.tenant_id == tenant_id)).all()
        )
        assert titles == {"Original Inside", "Snapshotted Before Fifo"}

    # Snapshot creation enforces max_upload_bytes and leaves no temp file behind.
    oversize_root = tmp_path / "oversize_root"
    oversize_root.mkdir()
    (oversize_root / "big.epub").write_bytes(epub_factory("Too Big"))
    snap_tmp = tmp_path / "snap_tmp"
    snap_tmp.mkdir()
    root_fd = bulk_import_module.open_directory_nofollow(oversize_root)
    try:
        with pytest.raises(bulk_import_module.ApiError) as exc_info:
            bulk_import_module._snapshot_file(
                Path("big.epub"),
                root_fd=root_fd,
                snapshot_dir=snap_tmp,
                max_upload_bytes=16,
            )
        assert exc_info.value.status == 413
        assert list(snap_tmp.iterdir()) == []
    finally:
        os.close(root_fd)


def test_bulk_import_per_file_errors_never_abort_batch(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Session(db_engine) as session:
        user = create_user(session, "eli@example.com", "password")
        session.commit()
        tenant_id = user.tenant_id

    import_dir = tmp_path / "batch"
    import_dir.mkdir()

    # 1. OPF with an unknown XML encoding raises LookupError inside validate_epub().
    bad_encoding_opf = (
        b'<?xml version="1.0" encoding="not-a-real-encoding"?>'
        b'<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        b'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        b"<dc:title>Broken</dc:title></metadata></package>"
    )
    (import_dir / "bad-encoding.epub").write_bytes(
        epub_factory(overrides={OPF_PATH: bad_encoding_opf})
    )
    # 2. A file that triggers BadZipFile during scan.
    (import_dir / "bad-zip.epub").write_bytes(epub_factory("Will Raise BadZipFile"))
    # 3. A file that passes scan but raises an unexpected error during import.
    (import_dir / "import-crash.epub").write_bytes(epub_factory("Will Fail On Import"))
    # 4. A valid EPUB that must still be imported.
    (import_dir / "good.epub").write_bytes(epub_factory("Good Book"))

    real_validate = bulk_import_module.validate_epub

    def _validate_with_zip_error(path: Path, filename: str) -> str:
        if filename == "bad-zip.epub":
            raise BadZipFile("corrupt zip header")
        return real_validate(path, filename)

    real_import_book = bulk_import_module.import_book

    def _import_with_crash(*args, **kwargs):
        if kwargs.get("filename") == "import-crash.epub":
            raise RuntimeError("unexpected import failure")
        return real_import_book(*args, **kwargs)

    monkeypatch.setattr(bulk_import_module, "validate_epub", _validate_with_zip_error)
    monkeypatch.setattr(bulk_import_module, "import_book", _import_with_crash)

    report = tmp_path / "errors-report.json"
    code = main(
        [
            "books",
            "import",
            str(import_dir),
            "--user",
            "eli@example.com",
            "--report",
            str(report),
        ]
    )
    capsys.readouterr()
    assert code == 1
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["summary"] == {
        "total": 4,
        "imported": 1,
        "converted": 0,
        "repaired": 0,
        "duplicate": 0,
        "skipped": 0,
        "failed": 3,
    }
    failures = {item["path"]: item["reason"] for item in data["failures"]}
    assert "bad-encoding.epub" in failures
    assert "not-a-real-encoding" in failures["bad-encoding.epub"]
    assert failures["bad-zip.epub"] == "corrupt zip header"
    assert failures["import-crash.epub"] == "unexpected import failure"

    with Session(db_engine) as session:
        titles = session.scalars(
            select(Book.title).where(Book.tenant_id == tenant_id)
        ).all()
        assert titles == ["Good Book"]


class _RepairConverter:
    """Stub: `repaired` maps a marker in the broken source to the rewritten bytes."""

    def __init__(self, repaired: dict[bytes, bytes]):
        self.repaired = repaired
        self.calls: list[str] = []

    def convert(self, source: Path, output) -> None:
        raise AssertionError("no Kindle files in this batch")

    def repair(self, source: Path, output) -> None:
        data = source.read_bytes()
        marker = next(m for m in self.repaired if m in data)
        self.calls.append(marker.decode())
        # Like Calibre, never emit the same bytes twice.
        buffer = BytesIO(self.repaired[marker])
        with ZipFile(buffer, "a") as archive:
            archive.writestr("run", str(len(self.calls)))
        output.write(buffer.getvalue())


def test_bulk_import_repairs_invalid_epubs(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with Session(db_engine) as session:
        create_user(session, "eli@example.com", "password")
        session.commit()
    import_dir = tmp_path / "broken"
    import_dir.mkdir()
    markers = [b"marker-fixable", b"marker-hopeless", b"marker-untitled"]
    for marker in markers:
        (import_dir / f"{marker.decode()}.epub").write_bytes(
            epub_factory(overrides={OPF_PATH: b"<broken", marker.decode(): b""})
        )
    stub = _RepairConverter(
        {
            b"marker-fixable": epub_factory("Mended Book"),
            b"marker-hopeless": epub_factory(overrides={OPF_PATH: b"<still"}),
            b"marker-untitled": epub_factory("Unknown"),
        }
    )
    monkeypatch.setattr(
        bulk_import_module, "SocketConverter", lambda _settings, **_: stub
    )
    report = tmp_path / "report.json"
    args = ["books", "import", str(import_dir), "--user", "eli@example.com"]

    assert main([*args, "--dry-run", "--report", str(report)]) == 1
    assert stub.calls == []
    capsys.readouterr()

    assert main([*args, "--report", str(report)]) == 1
    out = capsys.readouterr().out
    assert 'REPAIRED      marker-fixable.epub -> "Mended Book"' in out
    assert "1 imported (0 converted, 1 repaired)" in out
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["summary"]["repaired"] == 1
    reasons = {item["path"]: item["reason"] for item in data["failures"]}
    assert set(reasons) == {"marker-hopeless.epub", "marker-untitled.epub"}
    assert "OPF package" in reasons["marker-hopeless.epub"]
    assert "repair failed: OPF package" in reasons["marker-hopeless.epub"]
    assert reasons["marker-untitled.epub"].endswith("Repaired EPUB has no title.")

    assert main(args) == 1
    assert "0 imported (0 converted), 1 duplicate" in capsys.readouterr().out
    with Session(db_engine) as session:
        assert session.scalars(select(Book.title)).all() == ["Mended Book"]


@pytest.mark.parametrize("first", ["kindle", "repair"])
def test_bulk_import_stops_converting_when_converter_unavailable(
    db_engine: Engine,
    epub_factory,
    cli_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    first: str,
) -> None:
    with Session(db_engine) as session:
        create_user(session, "eli@example.com", "password")
        session.commit()
    import_dir = tmp_path / "down"
    import_dir.mkdir()
    for name in ("a-one", "b-two"):
        (import_dir / f"{name}.mobi").write_bytes(
            _make_mobi_with_exth(title=name, authors=["Some Author"])
        )
    if first == "repair":
        for name in ("c-bad", "d-bad"):
            (import_dir / f"{name}.epub").write_bytes(
                epub_factory(overrides={OPF_PATH: b"<broken", name: b""})
            )
    (import_dir / "e-good.epub").write_bytes(epub_factory("Good Book"))
    calls: list[Path] = []

    class Down:
        def convert(self, source: Path, output) -> None:
            calls.append(source)
            raise ConverterUnavailable()

        repair = convert

    monkeypatch.setattr(
        bulk_import_module, "SocketConverter", lambda _settings, **_: Down()
    )
    report = tmp_path / "report.json"
    args = ["books", "import", str(import_dir), "--user", "eli@example.com"]
    assert main([*args, "--report", str(report)]) == 1
    capsys.readouterr()
    assert len(calls) == 1
    files = {
        item["path"]: (item["status"], item["reason"])
        for item in json.loads(report.read_text(encoding="utf-8"))["files"]
    }
    assert files["e-good.epub"][0] == "imported"
    skipped = ("skipped", "converter unavailable")
    if first == "repair":
        assert files["c-bad.epub"][0] == "failed"
        assert files["d-bad.epub"] == skipped
        assert files["a-one.mobi"] == files["b-two.mobi"] == skipped
    else:
        assert files["a-one.mobi"][0] == "failed"
        assert files["b-two.mobi"] == skipped

    # A rerun tries the converter again.
    assert main(args) == 1
    assert len(calls) == 2
