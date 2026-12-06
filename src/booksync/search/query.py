import math
import re
from html import escape
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.books import get_book

# The config is a SQL constant, matching the generated vector and its GIN index.
# Rank is widened to float8 so cursor comparisons round-trip the float4 exactly.
SEARCH_SQL = """
WITH matches AS (
    SELECT t.*, b.id AS book_id, b.title AS book_title,
           ts_rank(t.tsv, websearch_to_tsquery('english', :q))::float8 AS rank
    FROM book_text t
    JOIN book_files f ON f.blob_sha256 = t.blob_sha256
    JOIN books b ON b.tenant_id = f.tenant_id AND b.id = f.book_id
    WHERE b.tenant_id = :tenant_id
      AND t.tsv @@ websearch_to_tsquery('english', :q)
      AND b.removed_at IS NULL AND b.purged_at IS NULL
      AND f.index_state = 'ready'
      {book_filter}
), page AS (
    SELECT * FROM matches
    {cursor_filter}
    ORDER BY rank DESC, book_id, blob_sha256, seq
    LIMIT :limit
)
SELECT p.*,
       ts_headline('english', p.text, websearch_to_tsquery('english', :q),
                   :headline_options) AS marked,
       (SELECT max(t.char_start + char_length(t.text)) FROM book_text t
        WHERE t.blob_sha256 = p.blob_sha256
          AND t.spine_index = p.spine_index) AS spine_length
FROM page p
ORDER BY rank DESC, book_id, blob_sha256, seq
"""


def _marked_text(marked: str) -> tuple[str, list[tuple[int, int]]]:
    parts = []
    spans = []
    position = length = 0
    for match in re.finditer(r"\x01(.*?)\x02", marked, re.DOTALL):
        prefix = marked[position : match.start()]
        parts.extend((prefix, match[1]))
        length += len(prefix)
        spans.append((length, length + len(match[1])))
        length += len(match[1])
        position = match.end()
    parts.append(marked[position:])
    return "".join(parts), spans


def _hit(row) -> dict:
    plain, spans = _marked_text(row.marked)
    start, end = spans[0] if spans else (0, min(160, len(plain)))
    # Adjacent marked words form a useful Readium quote for phrase queries.
    for left, right in spans[1:]:
        if plain[end:left].isspace():
            end = right
        else:
            break
    lo, hi = max(0, start - 80), min(len(plain), end + 160)
    parts = ["…"] if lo else []
    position = lo
    for left, right in spans:
        if right <= lo or left >= hi:
            continue
        left, right = max(lo, left), min(hi, right)
        parts.extend(
            (
                escape(plain[position:left]),
                "<mark>",
                escape(plain[left:right]),
                "</mark>",
            )
        )
        position = right
    parts.append(escape(plain[position:hi]))
    if hi < len(plain):
        parts.append("…")
    # HighlightAll preserves the full text. Fall back to locating the quote if
    # Postgres's headline parser normalizes a particular input differently.
    original = row.text
    if plain != original:
        found = original.find(plain[start:end])
        start, end = (
            (found, found + end - start) if found >= 0 else (0, min(160, len(original)))
        )
    return {
        "book_id": str(row.book_id),
        "book_title": row.book_title,
        "snippet": "".join(parts),
        "locator": {
            "href": row.href,
            "type": "application/xhtml+xml",
            "locations": {
                "progression": (row.char_start + start) / max(1, row.spine_length)
            },
            "text": {
                "before": original[max(0, start - 80) : start],
                "highlight": original[start:end],
                "after": original[end : end + 80],
            },
        },
        "rank": row.rank,
    }


def search(
    session: Session,
    *,
    tenant_id: UUID,
    q: str,
    book_id: UUID | None,
    limit: int,
    page_token: str | None,
) -> dict:
    if book_id is not None:
        get_book(session, tenant_id, book_id)  # 404 for another tenant's book
    filters = {"q": q, "book_id": str(book_id) if book_id else None}
    params = {
        "q": q,
        "tenant_id": tenant_id,
        "book_id": book_id,
        "limit": limit + 1,
        "headline_options": "HighlightAll=true, StartSel=\x01, StopSel=\x02",
    }
    cursor_filter = ""
    if page_token is not None:
        cursor = decode_page_token(page_token)
        try:
            if cursor["filters"] != filters:
                raise ValueError
            rank = cursor["rank"]
            seq = cursor["seq"]
            sha = cursor["sha"]
            if (
                type(rank) is not float
                or not math.isfinite(rank)
                or rank < 0
                or type(seq) is not int
                or seq < 0
                or not isinstance(sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", sha)
            ):
                raise ValueError
            params.update(rank=rank, seq=seq, sha=sha, id=UUID(cursor["id"]))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        cursor_filter = """WHERE (-rank, book_id, blob_sha256, seq) >
            (-CAST(:rank AS float8), CAST(:id AS uuid), :sha, :seq)"""
    statement = text(
        SEARCH_SQL.format(
            book_filter="AND b.id = :book_id" if book_id else "",
            cursor_filter=cursor_filter,
        )
    )
    rows = session.execute(statement, params).all()
    token = None
    if len(rows) > limit:
        last = rows[limit - 1]
        token = encode_page_token(
            dict(
                filters=filters,
                rank=last.rank,
                id=str(last.book_id),
                sha=last.blob_sha256,
                seq=last.seq,
            )
        )
    pending = session.scalars(
        text("""
        SELECT DISTINCT b.id FROM books b
        JOIN book_files f ON f.tenant_id = b.tenant_id AND f.book_id = b.id
        WHERE b.tenant_id = :tenant_id AND b.removed_at IS NULL AND b.purged_at IS NULL
          AND f.role = 'epub' AND f.index_state <> 'ready'
        ORDER BY b.id
    """),
        {"tenant_id": tenant_id},
    ).all()
    return {
        "hits": [_hit(row) for row in rows[:limit]],
        "next_page_token": token,
        "index_pending": [str(id) for id in pending],
    }
