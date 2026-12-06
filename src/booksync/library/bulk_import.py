"""Bulk import a local directory of ebooks with dedupe, cleanup, and reporting."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import stat
import struct
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TextIO
from uuid import NAMESPACE_DNS, UUID, uuid5

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from booksync.auth.users import find_user
from booksync.config import Settings
from booksync.converter import Converter, ConverterUnavailable, SocketConverter
from booksync.epub.metadata import MAX_TEXT, EpubMetadata, extract_metadata
from booksync.epub.safezip import ZIP_ERRORS, SafeZip
from booksync.epub.validate import InvalidEpub, validate_epub
from booksync.errors import ApiError
from booksync.library.cleanup import clean_metadata, clean_title, dedupe_key
from booksync.library.filenames import safe_filename
from booksync.library.upload import (
    UnsafePathError,
    detect_book_format,
    import_book,
    open_directory_nofollow,
    open_regular_file_nofollow,
)
from booksync.models import Book, BookFile
from booksync.storage import CHUNK_SIZE, BlobStore, IncomingBlob

logger = logging.getLogger(__name__)

# Deterministic synthetic device id for CLI imports (only recorded in field_meta
# if an import un-removes a previously removed book; never inserts a Device row).
CLI_IMPORT_DEVICE_ID = uuid5(NAMESPACE_DNS, "booksync.cli.import")

MAX_MOBI_RECORD0 = 1024 * 1024
MAX_EXTH_RECORDS = 256
CONVERTER_DOWN = "converter unavailable"


class _ConverterDown(Exception):
    """A conversion was not attempted because the converter already failed us."""


class _StopWhenUnavailable:
    """Send no more work to a converter after it first proves unavailable."""

    def __init__(self, converter: Converter):
        self.converter = converter
        self.down = False

    def convert(self, source: Path, output: IncomingBlob) -> None:
        self._call(self.converter.convert, source, output)

    def repair(self, source: Path, output: IncomingBlob) -> None:
        self._call(self.converter.repair, source, output)

    def _call(self, method, source: Path, output: IncomingBlob) -> None:
        if self.down:
            raise _ConverterDown(CONVERTER_DOWN)
        try:
            method(source, output)
        except ConverterUnavailable:
            self.down = True
            raise


def _repair_epub(
    converter: Converter,
    snapshot_path: Path,
    *,
    filename: str,
    data_dir: Path,
    max_upload_bytes: int,
) -> tuple[int, str]:
    """Normalize an invalid EPUB once; replace the snapshot only if now valid."""
    with IncomingBlob(data_dir, max_upload_bytes) as repaired:
        converter.repair(snapshot_path, repaired)
        sha256 = repaired.finish()
        validate_epub(repaired.path, filename)
        # Reruns recognize a repaired book only by title/author (Calibre output
        # is not byte-stable), and its placeholder title would merge strangers.
        if (extract_metadata(repaired.path).title or "").casefold() == "unknown":
            raise ApiError(
                422, "invalid_epub", "Invalid EPUB", "Repaired EPUB has no title."
            )
        os.replace(repaired.path, snapshot_path)
        return repaired.size, sha256


def _validate_or_repair(
    converter: Converter,
    snapshot_path: Path,
    *,
    filename: str,
    data_dir: Path,
    max_upload_bytes: int,
    dry_run: bool,
) -> tuple[int, str] | None:
    """None if the EPUB is valid as is; size and sha256 if it was repaired."""
    try:
        validate_epub(snapshot_path, filename)
        return None
    except InvalidEpub as invalid:
        failure = f"EPUB validation failed: {invalid.check}"
        if not dry_run:
            try:
                return _repair_epub(
                    converter,
                    snapshot_path,
                    filename=filename,
                    data_dir=data_dir,
                    max_upload_bytes=max_upload_bytes,
                )
            except _ConverterDown:
                raise
            except Exception as error:
                if isinstance(error, InvalidEpub):
                    why = error.check
                elif isinstance(error, ApiError):
                    why = error.detail
                else:
                    why = str(error) or type(error).__name__
                failure += f"; repair failed: {why}"
        raise ApiError(422, "invalid_epub", "Invalid EPUB", failure) from invalid


@dataclass(frozen=True)
class Candidate:
    path: Path
    rel_path: str
    format: Literal["epub", "kindle"]
    size: int
    sha256: str
    title: str | None
    authors: list[dict]
    has_isbn: bool
    key: tuple[str, str] | None
    snapshot_path: Path | None = None
    repaired: bool = False


@dataclass
class DuplicateGroup:
    kind: Literal["sha256", "metadata"]
    key: str
    winner: Candidate
    losers: list[Candidate]
    in_library: bool = False


@dataclass
class DedupePlan:
    to_import: list[Candidate]
    duplicates: dict[str, str]  # rel_path -> reason
    groups: list[DuplicateGroup]


@dataclass
class FileOutcome:
    rel_path: str
    status: Literal[
        "imported",
        "converted",
        "repaired",
        "would_import",
        "would_convert",
        "duplicate",
        "skipped",
        "failed",
    ]
    reason: str | None = None
    format: Literal["epub", "kindle"] | None = None
    title: str | None = None
    authors: list[dict] = field(default_factory=list)
    sha256: str | None = None
    book_id: str | None = None


@dataclass
class BulkImportSummary:
    directory: str
    user: str
    dry_run: bool
    imported: int = 0
    converted: int = 0
    repaired: int = 0
    duplicate: int = 0
    skipped: int = 0
    failed: int = 0
    groups: list[DuplicateGroup] = field(default_factory=list)
    outcomes: list[FileOutcome] = field(default_factory=list)


def extract_mobi_metadata(
    path: Path, *, root: Path | None = None, root_fd: int | None = None
) -> EpubMetadata:
    """Best-effort bounded PalmDB/MOBI/EXTH metadata reader for pre-scan grouping.

    Never executes external tools or decompresses book content. Any malformed or
    minimal MOBI header simply yields an empty `EpubMetadata` so filename
    parsing can take over.
    """
    result = EpubMetadata()
    try:
        with open_regular_file_nofollow(path, root=root, root_fd=root_fd) as source:
            file_size = os.fstat(source.fileno()).st_size
            if file_size < 86:
                return result
            header = source.read(78)
            if len(header) < 78 or header[60:68] != b"BOOKMOBI":
                return result
            (num_records,) = struct.unpack_from(">H", header, 76)
            if num_records < 1:
                return result
            table = source.read(16 if num_records > 1 else 8)
            if len(table) < 8:
                return result
            (rec0_offset,) = struct.unpack_from(">I", table, 0)
            if num_records > 1 and len(table) >= 16:
                (rec1_offset,) = struct.unpack_from(">I", table, 8)
                rec0_end = rec1_offset if rec1_offset > rec0_offset else file_size
            else:
                rec0_end = file_size
            if rec0_offset >= file_size or rec0_end > file_size:
                return result
            rec0_len = min(rec0_end - rec0_offset, MAX_MOBI_RECORD0)
            if rec0_len < 32:
                return result
            source.seek(rec0_offset)
            rec0 = source.read(rec0_len)
    except OSError:
        return result

    if len(rec0) < 32 or rec0[16:20] != b"MOBI":
        return result
    (mobi_len,) = struct.unpack_from(">I", rec0, 20)
    (encoding_code,) = struct.unpack_from(">I", rec0, 28)
    encoding = "cp1252" if encoding_code == 1252 else "utf-8"

    title: str | None = None
    if len(rec0) >= 92:
        full_name_offset, full_name_length = struct.unpack_from(">II", rec0, 84)
        if (
            0 < full_name_offset
            and 0 < full_name_length <= 4096
            and full_name_offset + full_name_length <= len(rec0)
        ):
            raw = rec0[full_name_offset : full_name_offset + full_name_length]
            decoded = raw.decode(encoding, "replace").replace("\x00", "").strip()
            if decoded:
                title = decoded[:MAX_TEXT]

    authors: list[dict] = []
    identifiers: list[dict] = []
    if mobi_len >= 116 and len(rec0) >= 132:
        (exth_flags,) = struct.unpack_from(">I", rec0, 128)
        exth_offset = 16 + mobi_len
        if (
            (exth_flags & 0x40)
            and exth_offset + 12 <= len(rec0)
            and rec0[exth_offset : exth_offset + 4] == b"EXTH"
        ):
            _exth_len, exth_count = struct.unpack_from(">II", rec0, exth_offset + 4)
            pos = exth_offset + 12
            for _ in range(min(exth_count, MAX_EXTH_RECORDS)):
                if pos + 8 > len(rec0):
                    break
                rec_type, rec_len = struct.unpack_from(">II", rec0, pos)
                if rec_len < 8 or pos + rec_len > len(rec0):
                    break
                payload = rec0[pos + 8 : pos + rec_len]
                pos += rec_len
                text = payload.decode(encoding, "replace").replace("\x00", "").strip()
                if not text:
                    continue
                if rec_type == 503:
                    title = text[:MAX_TEXT]
                elif rec_type == 100 and len(authors) < 100:
                    authors.append({"name": text[:MAX_TEXT]})
                elif rec_type == 104 and len(identifiers) < 100:
                    identifiers.append({"scheme": "isbn", "value": text[:MAX_TEXT]})

    result.title = title
    result.authors = authors
    result.identifiers = identifiers
    return result


def select_winner(candidates: Sequence[Candidate]) -> Candidate:
    """Pick the best copy in a duplicate group.

    Priority: native EPUB > Kindle, then intact > repaired, has ISBN, larger size,
    then lexicographically first relative path for determinism.
    """
    return min(
        candidates,
        key=lambda c: (
            0 if c.format == "epub" else 1,
            c.repaired,
            0 if c.has_isbn else 1,
            -c.size,
            c.rel_path,
        ),
    )


def _format_group_key(key: tuple[str, str]) -> str:
    title, surname = key
    return f"{title} | {surname}" if surname else title


def plan_dedupe(
    candidates: Sequence[Candidate],
    existing_sha256s: set[str],
    existing_keys: set[tuple[str, str]],
) -> DedupePlan:
    """Dedupe candidates by sha256, then normalized (title, first-author surname),
    then against the user's existing library.
    """
    duplicates: dict[str, str] = {}
    groups: list[DuplicateGroup] = []

    # 1. Byte-identical duplicates within the batch.
    by_sha: dict[str, list[Candidate]] = {}
    for candidate in candidates:
        by_sha.setdefault(candidate.sha256, []).append(candidate)

    unique_bytes: list[Candidate] = []
    sha_group_by_winner: dict[str, DuplicateGroup] = {}
    for sha256, members in by_sha.items():
        if len(members) == 1:
            unique_bytes.append(members[0])
            continue
        winner = select_winner(members)
        losers = [m for m in members if m.rel_path != winner.rel_path]
        group = DuplicateGroup(
            kind="sha256",
            key=f"sha256:{sha256[:12]}",
            winner=winner,
            losers=losers,
        )
        groups.append(group)
        sha_group_by_winner[winner.rel_path] = group
        for loser in losers:
            duplicates[loser.rel_path] = (
                f"byte-identical duplicate of {winner.rel_path}"
            )
        unique_bytes.append(winner)

    # 2. Normalized (title, first-author surname) duplicates within the batch.
    by_key: dict[tuple[str, str], list[Candidate]] = {}
    unkeyed: list[Candidate] = []
    for candidate in unique_bytes:
        if candidate.key is None:
            unkeyed.append(candidate)
        else:
            by_key.setdefault(candidate.key, []).append(candidate)

    survivors: list[Candidate] = list(unkeyed)
    meta_group_by_winner: dict[str, DuplicateGroup] = {}
    for key, members in by_key.items():
        if len(members) == 1:
            survivors.append(members[0])
            continue
        winner = select_winner(members)
        losers = [m for m in members if m.rel_path != winner.rel_path]
        group = DuplicateGroup(
            kind="metadata",
            key=_format_group_key(key),
            winner=winner,
            losers=losers,
        )
        groups.append(group)
        meta_group_by_winner[winner.rel_path] = group
        for loser in losers:
            duplicates[loser.rel_path] = f"duplicate of {winner.rel_path}"
        survivors.append(winner)

    # 3. Skip books already present in the user's library.
    to_import: list[Candidate] = []
    for candidate in sorted(survivors, key=lambda c: c.rel_path):
        if candidate.sha256 in existing_sha256s:
            duplicates[candidate.rel_path] = "already in library (sha256)"
            if candidate.rel_path in sha_group_by_winner:
                sha_group_by_winner[candidate.rel_path].in_library = True
            if candidate.rel_path in meta_group_by_winner:
                meta_group_by_winner[candidate.rel_path].in_library = True
        elif candidate.key is not None and candidate.key in existing_keys:
            duplicates[candidate.rel_path] = "already in library"
            if candidate.rel_path in sha_group_by_winner:
                sha_group_by_winner[candidate.rel_path].in_library = True
            if candidate.rel_path in meta_group_by_winner:
                meta_group_by_winner[candidate.rel_path].in_library = True
        else:
            to_import.append(candidate)

    groups.sort(key=lambda g: (g.kind, g.key, g.winner.rel_path))
    return DedupePlan(to_import=to_import, duplicates=duplicates, groups=groups)


def _snapshot_file(
    rel_path: Path,
    *,
    root_fd: int,
    snapshot_dir: Path,
    max_upload_bytes: int,
) -> tuple[Path, int, str]:
    """Open `rel_path` once under pinned `root_fd` and snapshot bounded bytes.

    Uses `O_NOFOLLOW | O_NONBLOCK` + `fstat(S_ISREG)` via
    `open_regular_file_nofollow`, enforcing `max_upload_bytes` and computing
    sha256 in a single read pass.
    """
    digest = hashlib.sha256()
    size = 0
    snapshot_path: Path | None = None
    try:
        with open_regular_file_nofollow(rel_path, root_fd=root_fd) as source:
            if os.fstat(source.fileno()).st_size > max_upload_bytes:
                raise ApiError(
                    413,
                    "payload_too_large",
                    "Payload too large",
                    "Upload too large",
                )
            with tempfile.NamedTemporaryFile(dir=snapshot_dir, delete=False) as dest:
                snapshot_path = Path(dest.name)
                while chunk := source.read(CHUNK_SIZE):
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise ApiError(
                            413,
                            "payload_too_large",
                            "Payload too large",
                            "Upload too large",
                        )
                    dest.write(chunk)
                    digest.update(chunk)
    except Exception:
        if snapshot_path is not None:
            snapshot_path.unlink(missing_ok=True)
        raise
    assert snapshot_path is not None
    return snapshot_path, size, digest.hexdigest()


def _is_epub_mimetype(path: Path) -> bool:
    try:
        with SafeZip(path) as archive:
            if "mimetype" not in archive.entries:
                return False
            with archive.open("mimetype") as source:
                return source.read(21) == b"application/epub+zip"
    except (*ZIP_ERRORS, OSError, ValueError):
        return False


def _walk_dir_fd(root_fd: int) -> list[tuple[Path, str | None]]:
    """Walk relative entries under pinned `root_fd` without following symlinks."""
    entries: list[tuple[Path, str | None]] = []
    o_directory = getattr(os, "O_DIRECTORY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)

    def _walk(dir_fd: int, prefix: Path) -> None:
        names = sorted(os.listdir(dir_fd))
        kept_dirs: list[str] = []
        for name in names:
            rel = prefix / name if prefix != Path(".") else Path(name)
            try:
                st = os.lstat(name, dir_fd=dir_fd)
            except OSError:
                entries.append((rel, "unreadable"))
                continue
            if stat.S_ISLNK(st.st_mode):
                entries.append((rel, "symlink"))
                continue
            if stat.S_ISDIR(st.st_mode):
                kept_dirs.append(name)
                continue
            entries.append((rel, None))

        for name in kept_dirs:
            rel = prefix / name if prefix != Path(".") else Path(name)
            try:
                child_fd = os.open(
                    name,
                    os.O_RDONLY | o_directory | nofollow,
                    dir_fd=dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    entries.append((rel, "symlink"))
                elif exc.errno == errno.ENOTDIR:
                    try:
                        if stat.S_ISLNK(os.lstat(name, dir_fd=dir_fd).st_mode):
                            entries.append((rel, "symlink"))
                        else:
                            entries.append((rel, "not a regular file"))
                    except OSError:
                        entries.append((rel, "unreadable"))
                else:
                    entries.append((rel, "unreadable"))
                continue
            try:
                _walk(child_fd, rel)
            finally:
                os.close(child_fd)

    _walk(root_fd, Path("."))
    return entries


def _load_existing_library(
    session: Session, tenant_id: UUID
) -> tuple[set[str], set[tuple[str, str]]]:
    sha256s = set(
        session.scalars(
            select(BookFile.blob_sha256)
            .join(Book, Book.id == BookFile.book_id)
            .where(
                BookFile.tenant_id == tenant_id,
                Book.purged_at.is_(None),
                Book.removed_at.is_(None),
            )
        ).all()
    )
    rows = session.execute(
        select(Book.title, Book.authors).where(
            Book.tenant_id == tenant_id,
            Book.purged_at.is_(None),
            Book.removed_at.is_(None),
        )
    ).all()
    keys: set[tuple[str, str]] = set()
    for title, authors in rows:
        key = dedupe_key(title, authors or [])
        if key is not None:
            keys.add(key)
    return sha256s, keys


def _format_candidate_info(candidate: Candidate) -> str:
    isbn_label = "isbn" if candidate.has_isbn else "no-isbn"
    return f"[{candidate.format}, {isbn_label}, {candidate.size} bytes]"


def _format_authors(authors: Sequence[dict]) -> str:
    names = [
        a.get("name", "") for a in authors if isinstance(a, dict) and a.get("name")
    ]
    return ", ".join(names)


def _format_progress(index: int, total: int, outcome: FileOutcome) -> str:
    label = {
        "imported": "IMPORTED",
        "converted": "CONVERTED",
        "repaired": "REPAIRED",
        "would_import": "WOULD IMPORT",
        "would_convert": "WOULD CONVERT",
        "duplicate": "DUPLICATE",
        "skipped": "SKIPPED",
        "failed": "FAILED",
    }[outcome.status]
    detail = ""
    if outcome.status in {
        "imported",
        "converted",
        "repaired",
        "would_import",
        "would_convert",
    }:
        title = outcome.title or "(untitled)"
        authors = _format_authors(outcome.authors)
        detail = f' -> "{title}"' + (f" by {authors}" if authors else "")
    elif outcome.reason:
        detail = f" ({outcome.reason})"
    return f"[{index}/{total}] {label:<13} {outcome.rel_path}{detail}"


def _format_groups(groups: Sequence[DuplicateGroup]) -> list[str]:
    if not groups:
        return ["Duplicate groups: none."]
    lines = [f"Duplicate groups ({len(groups)}):"]
    for group in groups:
        suffix = " [already in library]" if group.in_library else ""
        lines.append(f"  Group ({group.kind}): {group.key}{suffix}")
        winner_info = _format_candidate_info(group.winner)
        lines.append(f"    WINNER: {group.winner.rel_path} {winner_info}")
        for loser in group.losers:
            lines.append(
                f"    LOSER:  {loser.rel_path} {_format_candidate_info(loser)}"
            )
    return lines


def _format_summary_line(summary: BulkImportSummary) -> str:
    prefix = "Dry run summary" if summary.dry_run else "Summary"
    repaired = f", {summary.repaired} repaired" if summary.repaired else ""
    return (
        f"{prefix}: {summary.imported} imported "
        f"({summary.converted} converted{repaired}), "
        f"{summary.duplicate} duplicate, {summary.skipped} skipped, "
        f"{summary.failed} failed."
    )


def _report_dict(summary: BulkImportSummary) -> dict:
    return {
        "directory": summary.directory,
        "user": summary.user,
        "dry_run": summary.dry_run,
        "summary": {
            "total": len(summary.outcomes),
            "imported": summary.imported,
            "converted": summary.converted,
            "repaired": summary.repaired,
            "duplicate": summary.duplicate,
            "skipped": summary.skipped,
            "failed": summary.failed,
        },
        "groups": [
            {
                "kind": group.kind,
                "key": group.key,
                "in_library": group.in_library,
                "winner": {
                    "path": group.winner.rel_path,
                    "format": group.winner.format,
                    "has_isbn": group.winner.has_isbn,
                    "size": group.winner.size,
                    "sha256": group.winner.sha256,
                    "title": group.winner.title,
                    "authors": group.winner.authors,
                },
                "losers": [
                    {
                        "path": loser.rel_path,
                        "format": loser.format,
                        "has_isbn": loser.has_isbn,
                        "size": loser.size,
                        "sha256": loser.sha256,
                        "title": loser.title,
                        "authors": loser.authors,
                    }
                    for loser in group.losers
                ],
            }
            for group in summary.groups
        ],
        "failures": [
            {"path": outcome.rel_path, "reason": outcome.reason}
            for outcome in summary.outcomes
            if outcome.status == "failed"
        ],
        "files": [
            {
                "path": outcome.rel_path,
                "status": outcome.status,
                "reason": outcome.reason,
                "format": outcome.format,
                "title": outcome.title,
                "authors": outcome.authors,
                "sha256": outcome.sha256,
                "book_id": outcome.book_id,
            }
            for outcome in summary.outcomes
        ],
    }


def write_report(summary: BulkImportSummary, report_path: Path) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.suffix.lower() == ".json":
        report_path.write_text(
            json.dumps(_report_dict(summary), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return
    lines = [
        "# Booksync Bulk Import Report",
        "",
        f"- Directory: `{summary.directory}`",
        f"- User: `{summary.user}`",
        f"- Dry run: `{summary.dry_run}`",
        f"- {_format_summary_line(summary)}",
        "",
        "## Duplicate Groups",
        "",
        *_format_groups(summary.groups),
        "",
    ]
    failures = [o for o in summary.outcomes if o.status == "failed"]
    if failures:
        lines.extend(["## Failures", ""])
        for outcome in failures:
            lines.append(f"- `{outcome.rel_path}`: {outcome.reason}")
        lines.append("")
    lines.extend(["## Files", ""])
    total = len(summary.outcomes)
    for index, outcome in enumerate(summary.outcomes, start=1):
        lines.append(f"- {_format_progress(index, total, outcome)}")
    lines.append("")
    report_path.write_text("\n".join(lines), encoding="utf-8")


def bulk_import(
    engine: Engine,
    settings: Settings,
    *,
    directory: Path,
    username: str,
    dry_run: bool = False,
    report_path: Path | None = None,
    converter: Converter | None = None,
    out: TextIO | None = None,
) -> BulkImportSummary:
    """Walk `directory`, dedupe against batch + library, and import via upload path."""
    stream = out if out is not None else sys.stdout
    try:
        root_fd = open_directory_nofollow(directory)
    except UnsafePathError as error:
        raise UnsafePathError(f"Import directory is a symlink: {directory}") from error
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError(f"Directory not found: {directory}") from error

    try:
        with Session(engine) as session:
            user = find_user(session, username)
            if user is None:
                raise ValueError("User not found.")
            user_id = user.id
            tenant_id = user.tenant_id
            resolved_username = user.username
            existing_sha256s, existing_keys = _load_existing_library(session, tenant_id)

        max_upload_bytes = settings.max_upload_mb * 1024**2
        store = BlobStore(settings.data_dir)
        active_converter = _StopWhenUnavailable(
            converter
            if converter is not None
            else SocketConverter(settings, wait_for_turn=True)
        )

        scratch = store.data_dir / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch, prefix="bulk-import-") as tmp_dir:
            snapshot_dir = Path(tmp_dir)
            entries = _walk_dir_fd(root_fd)
            candidates: list[Candidate] = []
            pre_outcomes: dict[str, FileOutcome] = {}

            for rel_path, walk_skip_reason in entries:
                rel_str = rel_path.as_posix()
                if walk_skip_reason is not None:
                    pre_outcomes[rel_str] = FileOutcome(
                        rel_path=rel_str, status="skipped", reason=walk_skip_reason
                    )
                    continue
                book_format: Literal["epub", "kindle"] | None = None
                snapshot_path: Path | None = None
                keep_snapshot = False
                repair: tuple[int, str] | None = None
                try:
                    snapshot_path, size, sha256 = _snapshot_file(
                        rel_path,
                        root_fd=root_fd,
                        snapshot_dir=snapshot_dir,
                        max_upload_bytes=max_upload_bytes,
                    )
                    book_format = detect_book_format(snapshot_path)
                    if book_format is None:
                        pre_outcomes[rel_str] = FileOutcome(
                            rel_path=rel_str,
                            status="skipped",
                            reason="unsupported format",
                        )
                        continue
                    if (
                        book_format == "epub"
                        and rel_path.suffix.lower() != ".epub"
                        and not _is_epub_mimetype(snapshot_path)
                    ):
                        pre_outcomes[rel_str] = FileOutcome(
                            rel_path=rel_str,
                            status="skipped",
                            reason="unsupported format",
                        )
                        continue
                    if book_format == "epub":
                        repair = _validate_or_repair(
                            active_converter,
                            snapshot_path,
                            filename=rel_path.name,
                            data_dir=store.data_dir,
                            max_upload_bytes=max_upload_bytes,
                            dry_run=dry_run,
                        )
                        if repair is not None:
                            size, sha256 = repair
                        meta = clean_metadata(
                            extract_metadata(snapshot_path), filename=rel_path.name
                        )
                    else:
                        meta = clean_metadata(
                            extract_mobi_metadata(snapshot_path), filename=rel_path.name
                        )
                    has_isbn = any(
                        ident.get("scheme") == "isbn" for ident in meta.identifiers
                    )
                    key = dedupe_key(
                        meta.title or clean_title(rel_path.stem), meta.authors
                    )
                    keep_snapshot = not dry_run
                except _ConverterDown:
                    pre_outcomes[rel_str] = FileOutcome(
                        rel_path=rel_str,
                        status="skipped",
                        reason=CONVERTER_DOWN,
                        format=book_format,
                    )
                    continue
                except UnsafePathError as error:
                    pre_outcomes[rel_str] = FileOutcome(
                        rel_path=rel_str,
                        status="skipped",
                        reason=str(error) or "symlink",
                    )
                    continue
                except ApiError as error:
                    pre_outcomes[rel_str] = FileOutcome(
                        rel_path=rel_str,
                        status="failed",
                        reason=error.detail,
                        format=book_format,
                    )
                    continue
                except Exception as error:
                    logger.warning("Scan failed for %s: %s", rel_str, error)
                    pre_outcomes[rel_str] = FileOutcome(
                        rel_path=rel_str,
                        status="failed",
                        reason=str(error) or type(error).__name__,
                        format=book_format,
                    )
                    continue
                finally:
                    if snapshot_path is not None and not keep_snapshot:
                        snapshot_path.unlink(missing_ok=True)

                candidates.append(
                    Candidate(
                        path=rel_path,
                        rel_path=rel_str,
                        format=book_format,
                        size=size,
                        sha256=sha256,
                        title=meta.title,
                        authors=meta.authors,
                        has_isbn=has_isbn,
                        key=key,
                        snapshot_path=snapshot_path if keep_snapshot else None,
                        repaired=repair is not None,
                    )
                )

            plan = plan_dedupe(candidates, existing_sha256s, existing_keys)
            by_rel = {candidate.rel_path: candidate for candidate in candidates}
            to_import_set = {candidate.rel_path for candidate in plan.to_import}

            for candidate in candidates:
                if (
                    candidate.rel_path not in to_import_set
                    and candidate.snapshot_path is not None
                ):
                    candidate.snapshot_path.unlink(missing_ok=True)

            summary = BulkImportSummary(
                directory=str(directory),
                user=resolved_username,
                dry_run=dry_run,
                groups=plan.groups,
            )
            seen_sha256s = set(existing_sha256s)
            seen_keys = set(existing_keys)

            total = len(entries)
            for index, (rel_path, _walk_skip_reason) in enumerate(entries, start=1):
                rel_str = rel_path.as_posix()
                if rel_str in pre_outcomes:
                    outcome = pre_outcomes[rel_str]
                    if outcome.status == "skipped":
                        summary.skipped += 1
                    else:
                        summary.failed += 1
                elif rel_str in plan.duplicates:
                    candidate = by_rel[rel_str]
                    outcome = FileOutcome(
                        rel_path=rel_str,
                        status="duplicate",
                        reason=plan.duplicates[rel_str],
                        format=candidate.format,
                        title=candidate.title,
                        authors=candidate.authors,
                        sha256=candidate.sha256,
                    )
                    summary.duplicate += 1
                elif rel_str in to_import_set:
                    candidate = by_rel[rel_str]
                    if candidate.sha256 in seen_sha256s or (
                        candidate.key is not None and candidate.key in seen_keys
                    ):
                        if candidate.snapshot_path is not None:
                            candidate.snapshot_path.unlink(missing_ok=True)
                        outcome = FileOutcome(
                            rel_path=rel_str,
                            status="duplicate",
                            reason="already in library",
                            format=candidate.format,
                            title=candidate.title,
                            authors=candidate.authors,
                            sha256=candidate.sha256,
                        )
                        summary.duplicate += 1
                    elif dry_run:
                        status: Literal["would_import", "would_convert"] = (
                            "would_convert"
                            if candidate.format == "kindle"
                            else "would_import"
                        )
                        outcome = FileOutcome(
                            rel_path=rel_str,
                            status=status,
                            format=candidate.format,
                            title=candidate.title,
                            authors=candidate.authors,
                            sha256=candidate.sha256,
                        )
                        summary.imported += 1
                        if candidate.format == "kindle":
                            summary.converted += 1
                        seen_sha256s.add(candidate.sha256)
                        if candidate.key is not None:
                            seen_keys.add(candidate.key)
                    else:
                        try:
                            assert candidate.snapshot_path is not None
                            with Session(engine) as session:
                                book, deduplicated = import_book(
                                    session,
                                    store,
                                    path=candidate.snapshot_path,
                                    size=candidate.size,
                                    sha256=candidate.sha256,
                                    filename=safe_filename(candidate.path.name),
                                    device_id=CLI_IMPORT_DEVICE_ID,
                                    user_id=user_id,
                                    converter=active_converter,
                                    max_upload_bytes=max_upload_bytes,
                                )
                        except _ConverterDown:
                            outcome = FileOutcome(
                                rel_path=rel_str,
                                status="skipped",
                                reason=CONVERTER_DOWN,
                                format=candidate.format,
                                title=candidate.title,
                                authors=candidate.authors,
                                sha256=candidate.sha256,
                            )
                            summary.skipped += 1
                        except ApiError as error:
                            outcome = FileOutcome(
                                rel_path=rel_str,
                                status="failed",
                                reason=error.detail,
                                format=candidate.format,
                                title=candidate.title,
                                authors=candidate.authors,
                                sha256=candidate.sha256,
                            )
                            summary.failed += 1
                        except Exception as error:
                            logger.warning("Import failed for %s: %s", rel_str, error)
                            outcome = FileOutcome(
                                rel_path=rel_str,
                                status="failed",
                                reason=str(error) or type(error).__name__,
                                format=candidate.format,
                                title=candidate.title,
                                authors=candidate.authors,
                                sha256=candidate.sha256,
                            )
                            summary.failed += 1
                        else:
                            if deduplicated:
                                outcome = FileOutcome(
                                    rel_path=rel_str,
                                    status="duplicate",
                                    reason="already in library",
                                    format=candidate.format,
                                    title=book.get("title") or candidate.title,
                                    authors=book.get("authors") or candidate.authors,
                                    sha256=candidate.sha256,
                                    book_id=book.get("id"),
                                )
                                summary.duplicate += 1
                            else:
                                imported_status: Literal[
                                    "imported", "converted", "repaired"
                                ] = "imported"
                                if candidate.format == "kindle":
                                    imported_status = "converted"
                                elif candidate.repaired:
                                    imported_status = "repaired"
                                outcome = FileOutcome(
                                    rel_path=rel_str,
                                    status=imported_status,
                                    format=candidate.format,
                                    title=book.get("title") or candidate.title,
                                    authors=book.get("authors") or candidate.authors,
                                    sha256=candidate.sha256,
                                    book_id=book.get("id"),
                                )
                                summary.imported += 1
                                if candidate.format == "kindle":
                                    summary.converted += 1
                                if candidate.repaired:
                                    summary.repaired += 1
                            seen_sha256s.add(candidate.sha256)
                            if file_info := book.get("file"):
                                if epub_sha := file_info.get("sha256"):
                                    seen_sha256s.add(epub_sha)
                            if candidate.key is not None:
                                seen_keys.add(candidate.key)
                            actual_key = dedupe_key(
                                book.get("title"), book.get("authors") or []
                            )
                            if actual_key is not None:
                                seen_keys.add(actual_key)
                        finally:
                            if candidate.snapshot_path is not None:
                                candidate.snapshot_path.unlink(missing_ok=True)
                else:
                    continue

                summary.outcomes.append(outcome)
                print(_format_progress(index, total, outcome), file=stream, flush=True)

            if dry_run or summary.groups:
                for line in _format_groups(summary.groups):
                    print(line, file=stream)
            print(_format_summary_line(summary), file=stream)

            if report_path is not None:
                write_report(summary, report_path)
            return summary
    finally:
        os.close(root_fd)
