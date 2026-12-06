"""Pure metadata cleanup, filename parsing, and book dedupe-key normalization."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from booksync.epub.metadata import MAX_TEXT, EpubMetadata

# Trailing junk like " - libgen.li", " - z-lib.org", " — libgen".
_TRAILING_JUNK_RE = re.compile(
    r"\s*[-–—]\s*(?:libgen(?:\.li)?|z-lib(?:\.org)?)\s*$",
    re.IGNORECASE,
)
# Parenthesized or bracketed junk tokens like "(z-lib.org)", "[libgen.li]".
_BRACKETED_JUNK_RE = re.compile(
    r"[\(\[]\s*(?:z-lib(?:\.org)?|libgen(?:\.li)?)\s*[\)\]]",
    re.IGNORECASE,
)
# Standalone junk tokens anywhere in a title/stem.
_BARE_JUNK_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:z-lib(?:\.org)?|libgen(?:\.li)?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Leading empty brackets like "[] Title" or "[ ] Title".
_LEADING_EMPTY_BRACKETS_RE = re.compile(r"^(?:\s*\[\s*\]\s*)+")
# Underscore used in place of colon: "Title _ Subtitle" or "Title_ Subtitle".
_UNDERSCORE_COLON_RE = re.compile(r"(?<=\S)\s*_\s+")
# Calibre's leaked "[sort]" suffix at the end of an author name.
_CALIBRE_SORT_SUFFIX_RE = re.compile(r"\s*\[[^\]]*\]\s*$")
# Trailing publication parenthetical with a 4-digit year, e.g. "(1981, Bantam)".
_TRAILING_YEAR_PAREN_RE = re.compile(r"\s*\([^()]*\b(?:1[5-9]|20)\d{2}\b[^()]*\)\s*$")
# Author - Title separator (dash surrounded by whitespace).
_DASH_SEP_RE = re.compile(r"\s+[-–—]\s+")
# Title by Author separator (last " by " wins so "Stand by Me by Stephen King" works).
_BY_SEP_RE = re.compile(r"^(?P<title>.+)\s+by\s+(?P<author>.+)$", re.IGNORECASE)

_NAME_SUFFIXES = frozenset(
    {
        "jr",
        "sr",
        "ii",
        "iii",
        "iv",
        "v",
        "phd",
        "ph.d",
        "md",
        "m.d",
        "esq",
        "ed",
        "eds",
        "editor",
        "editors",
        "trans",
        "translator",
        "inc",
        "ltd",
        "llc",
        "co",
        "corp",
    }
)
_LEADING_ARTICLES = ("the ", "a ", "an ")


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def _collapse(value: str) -> str:
    return " ".join(value.split())


def _strip_junk(text: str) -> str:
    text = _nfc(text)
    had_junk = False
    while True:
        updated = _TRAILING_JUNK_RE.sub("", text)
        updated = _BRACKETED_JUNK_RE.sub("", updated)
        updated = _BARE_JUNK_RE.sub("", updated)
        if updated == text:
            break
        had_junk = True
        text = updated
    if had_junk:
        # Clean dangling punctuation left inside parens/brackets after stripping junk.
        text = re.sub(r"\(\s*[,;:\-–—\s]*\)", "", text)
        text = re.sub(r"\[\s*[,;:\-–—\s]*\]", "", text)
        text = re.sub(r",\s*\)", ")", text)
        text = re.sub(r"\(\s*,\s*", "(", text)
        text = re.sub(r"\s*[-–—]\s*$", "", text)
    text = _LEADING_EMPTY_BRACKETS_RE.sub("", text)
    return text


def clean_title(title: str | None) -> str | None:
    """Strip common download-site junk tokens, fix underscore colons, normalize."""
    if title is None:
        return None
    text = _strip_junk(title)
    text = _UNDERSCORE_COLON_RE.sub(": ", text)
    text = _collapse(text)[:MAX_TEXT]
    return text or None


def _is_name_suffix(part: str) -> bool:
    token = _collapse(part).lower().rstrip(".")
    return token in _NAME_SUFFIXES


def clean_author_name(name: str) -> tuple[str | None, str | None]:
    """Return `(display_name, inferred_sort_name)` for a single author string.

    - Drops Calibre's trailing `[sort]` suffix and leading `[]`.
    - Flips `Last, First` to `First Last` and returns `Last, First` as the sort form.
    - Leaves `First Last` and suffix forms like `Martin Luther King, Jr.` intact.
    """
    text = _nfc(name)
    text = _CALIBRE_SORT_SUFFIX_RE.sub("", text)
    text = _LEADING_EMPTY_BRACKETS_RE.sub("", text)
    text = _collapse(text)[:MAX_TEXT]
    if not text:
        return None, None
    if "," in text and not any(sep in text.lower() for sep in (";", " & ", " and ")):
        parts = [_collapse(part) for part in text.split(",")]
        if len(parts) == 2 and parts[0] and parts[1] and not _is_name_suffix(parts[1]):
            last, first = parts
            return _collapse(f"{first} {last}")[:MAX_TEXT], f"{last}, {first}"[
                :MAX_TEXT
            ]
        if (
            len(parts) == 3
            and parts[0]
            and parts[1]
            and parts[2]
            and not _is_name_suffix(parts[1])
            and _is_name_suffix(parts[2])
        ):
            last, first, suffix = parts
            return (
                _collapse(f"{first} {last}, {suffix}")[:MAX_TEXT],
                f"{last}, {first}, {suffix}"[:MAX_TEXT],
            )
    return text, None


def clean_author(author: dict) -> dict | None:
    """Clean one author dict, keeping `role` and preserving a `sort_name`."""
    raw_name = author.get("name")
    if not isinstance(raw_name, str):
        return None
    display_name, inferred_sort = clean_author_name(raw_name)
    if not display_name:
        return None
    cleaned: dict[str, str] = {"name": display_name}
    raw_sort = author.get("sort_name")
    sort_name = None
    if isinstance(raw_sort, str):
        sort_name = (
            _collapse(
                _LEADING_EMPTY_BRACKETS_RE.sub(
                    "", _CALIBRE_SORT_SUFFIX_RE.sub("", _nfc(raw_sort))
                )
            )[:MAX_TEXT]
            or None
        )
    if sort_name:
        cleaned["sort_name"] = sort_name
    elif inferred_sort:
        cleaned["sort_name"] = inferred_sort
    role = author.get("role")
    if isinstance(role, str) and role.strip():
        cleaned["role"] = _collapse(_nfc(role))[:MAX_TEXT]
    return cleaned


def _strip_year_parens(text: str) -> str:
    while True:
        updated = _TRAILING_YEAR_PAREN_RE.sub("", text)
        if updated == text:
            return text
        text = updated


def parse_filename(filename: str) -> tuple[str | None, list[dict]]:
    """Parse title and optional author from a book filename.

    Supports `Author - Title (Year, Publisher)` and `Title by Author` patterns,
    then cleans the resulting title and author.
    """
    stem = Path(filename).stem
    text = _collapse(_strip_junk(stem))
    if not text:
        return None, []
    author_raw: str | None = None
    title_raw: str = text
    dash_parts = _DASH_SEP_RE.split(text, maxsplit=1)
    if len(dash_parts) == 2 and dash_parts[0].strip() and dash_parts[1].strip():
        author_raw = dash_parts[0].strip()
        title_raw = _strip_year_parens(dash_parts[1].strip())
    else:
        match = _BY_SEP_RE.match(_strip_year_parens(text))
        if match:
            title_raw = _strip_year_parens(match.group("title").strip())
            author_raw = _strip_year_parens(match.group("author").strip())
        else:
            title_raw = _strip_year_parens(text)
    title = clean_title(title_raw)
    authors: list[dict] = []
    if author_raw:
        author = clean_author({"name": author_raw})
        if author is not None:
            authors.append(author)
    return title, authors


def _equals_filename_stem(raw_title: str | None, filename: str) -> bool:
    if not raw_title:
        return True
    norm_title = _collapse(_nfc(raw_title)).casefold()
    if not norm_title:
        return True
    path = Path(filename)
    candidates = {
        _collapse(_nfc(path.stem)).casefold(),
        _collapse(_nfc(path.name)).casefold(),
    }
    return norm_title in candidates


def _author_matches_existing(
    parsed_authors: Sequence[dict], existing_authors: Sequence[dict]
) -> bool:
    parsed_surname = first_author_surname(parsed_authors)
    if not parsed_surname:
        return False
    existing_surnames = {
        surname
        for author in existing_authors
        if (surname := first_author_surname([author]))
    }
    return parsed_surname in existing_surnames


def _is_raw_filename_title(
    raw_title: str, filename: str, parsed_authors: Sequence[dict]
) -> bool:
    """Return True when a title matching the filename has clear raw-filename cues.

    Removable download-site junk (such as `(z-lib.org)`) or trailing years do
    not by themselves justify splitting a valid embedded title on ` - ` or
    ` by `. Only a literal filename with its extension or an unambiguous
    `Last, First` parsed author justifies filename-style splitting.
    """
    path = Path(filename)
    norm_title = _collapse(_nfc(raw_title)).casefold()
    if path.suffix and norm_title == _collapse(_nfc(path.name)).casefold():
        return True
    if any(author.get("sort_name") for author in parsed_authors):
        return True
    return False


def clean_metadata(metadata: EpubMetadata, filename: str | None = None) -> EpubMetadata:
    """Clean extracted metadata in-place-safe fashion, with filename fallback."""
    cleaned_authors = [
        author for raw in metadata.authors if (author := clean_author(raw)) is not None
    ]
    cleaned_title = clean_title(metadata.title)
    cleaned_sort_title = clean_title(metadata.sort_title)

    fell_back = False
    if filename:
        if cleaned_title is None:
            parsed_title, parsed_authors = parse_filename(filename)
            if (
                cleaned_authors
                and parsed_authors
                and not _author_matches_existing(parsed_authors, cleaned_authors)
            ):
                fallback = clean_title(Path(filename).stem)
                if fallback:
                    fell_back = True
                    cleaned_title = fallback
            elif parsed_title:
                fell_back = True
                cleaned_title = parsed_title
                if not cleaned_authors and parsed_authors:
                    cleaned_authors = parsed_authors
        elif (
            not cleaned_authors
            and metadata.title
            and _equals_filename_stem(metadata.title, filename)
        ):
            parsed_title, parsed_authors = parse_filename(filename)
            if (
                parsed_title
                and parsed_authors
                and _is_raw_filename_title(metadata.title, filename, parsed_authors)
            ):
                fell_back = True
                cleaned_title = parsed_title
                cleaned_authors = parsed_authors
    if fell_back and (
        cleaned_sort_title is None
        or (filename and _equals_filename_stem(metadata.sort_title, filename))
        or cleaned_sort_title == clean_title(metadata.title)
    ):
        cleaned_sort_title = None

    return replace(
        metadata,
        title=cleaned_title,
        sort_title=cleaned_sort_title,
        authors=cleaned_authors,
    )


def normalize_text(value: str) -> str:
    """Accent-stripped, casefolded alphanumeric token string for fuzzy dedupe."""
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    folded = without_marks.casefold().replace("'", "").replace("\u2019", "")
    tokens = [
        "".join(ch for ch in chunk if ch.isalnum())
        for chunk in re.split(r"[^\w]+", folded)
    ]
    return " ".join(token for token in tokens if token)


def first_author_surname(authors: Sequence[dict | str]) -> str:
    """Normalized surname of the first author, or empty string if none."""
    if not authors:
        return ""
    first = authors[0]
    raw_name = first.get("name", "") if isinstance(first, dict) else first
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ""
    display, _ = clean_author_name(raw_name)
    if not display:
        return ""
    # Strip trailing ", Jr." / ", PhD" etc. before picking the last name token.
    parts = [part.strip() for part in display.split(",")]
    while len(parts) > 1 and _is_name_suffix(parts[-1]):
        parts.pop()
    base = parts[0]
    words = [word for word in base.split() if word]
    while len(words) > 1 and _is_name_suffix(words[-1]):
        words.pop()
    if not words:
        return ""
    return normalize_text(words[-1])


def dedupe_key(
    title: str | None, authors: Sequence[dict | str]
) -> tuple[str, str] | None:
    """Normalized `(title, first-author surname)` grouping key, or None if no title."""
    cleaned = clean_title(title)
    if not cleaned:
        return None
    norm_title = normalize_text(cleaned)
    for article in _LEADING_ARTICLES:
        if norm_title.startswith(article) and len(norm_title) > len(article):
            norm_title = norm_title[len(article) :]
            break
    if not norm_title:
        return None
    return norm_title, first_author_surname(authors)
