"""Read-only web projections using the REST API's team eligibility and shapes."""

import json
import math
import re
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.books import get_book
from booksync.models import Annotation, Book, Device, Position, User
from booksync.sync.entities import rest_annotation
from booksync.team import eligible_teammates, team_annotation_data

KINDS = ("highlight", "note", "bookmark", "ink")


def visible_annotations(tenant_id: UUID, user_id: UUID):
    return (
        select(Annotation)
        .join(Book, Book.id == Annotation.book_id)
        .where(
            Book.tenant_id == tenant_id,
            Book.purged_at.is_(None),
            Annotation.deleted_at.is_(None),
            or_(
                Annotation.user_id == user_id,
                Annotation.user_id.in_(eligible_teammates(tenant_id, user_id)),
            ),
        )
    )


def annotation_counts(
    session: Session, tenant_id: UUID, user_id: UUID, book_id: UUID
) -> dict[str, int]:
    """Count every visible kind without loading annotation payloads."""
    counts = dict(
        session.execute(
            visible_annotations(tenant_id, user_id)
            .with_only_columns(Annotation.kind, func.count())
            .where(Annotation.book_id == book_id)
            .group_by(Annotation.kind)
        ).all()
    )
    return {kind: counts.get(kind, 0) for kind in KINDS}


def annotations(
    session: Session,
    tenant_id: UUID,
    user_id: UUID,
    *,
    book_id: UUID | None = None,
    kind: str | None = None,
    page_token: str | None = None,
    limit: int = 100,
) -> dict:
    """A bounded personal/shared view with a lookahead row for keyset pagination."""
    if book_id is not None:
        get_book(session, tenant_id, book_id)
    statement = visible_annotations(tenant_id, user_id)
    if book_id is not None:
        statement = statement.where(Annotation.book_id == book_id)
    if kind is not None:
        statement = statement.where(Annotation.kind == kind)
    progression = func.coalesce(Annotation.total_progression, 2.0)
    key = (progression, Annotation.created_at, Annotation.user_id, Annotation.id)
    filters = {
        "web_reader": str(user_id),
        "tenant": str(tenant_id),
        "book": str(book_id) if book_id else None,
        "kind": kind,
    }
    if page_token:
        token = decode_page_token(page_token)
        try:
            if token["filters"] != filters:
                raise ValueError
            progress = token["progression"]
            if type(progress) not in (int, float) or not 0 <= progress <= 2:
                raise ValueError
            created = datetime.fromisoformat(token["created_at"])
            if created.tzinfo is None:
                raise ValueError
            after = (progress, created, UUID(token["user_id"]), UUID(token["id"]))
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        statement = statement.where(tuple_(*key) > tuple_(*after))
    statement = (
        statement.add_columns(Book.title, User.username, Device.name)
        .join(User, User.id == Annotation.user_id)
        .outerjoin(
            Device,
            (Device.id == Annotation.created_device_id)
            & (Device.user_id == user_id)
            & (Annotation.user_id == user_id),
        )
        .order_by(*key)
    )
    rows = list(session.execute(statement.limit(limit + 1)))
    next_token = None
    if len(rows) > limit:
        last = rows[limit - 1][0]
        next_token = encode_page_token(
            {
                "filters": filters,
                "progression": last.total_progression
                if last.total_progression is not None
                else 2.0,
                "created_at": last.created_at.isoformat(),
                "user_id": str(last.user_id),
                "id": str(last.id),
            }
        )
        rows = rows[:limit]
    items = []
    for row, title, username, device in rows:
        own = row.user_id == user_id
        item = (
            rest_annotation(row)
            if own
            else {"id": str(row.id), **team_annotation_data(row)}
        )
        items.append(
            {
                **item,
                "own": own,
                "owner": username,
                "device_name": device,
                "book_title": title,
                "total_progression": row.total_progression,
                "preview": ink_preview(item) if row.kind == "ink" else None,
            }
        )
    return {"items": items, "next_page_token": next_token}


def reading_order(item: dict) -> tuple:
    locator = item["locator"]
    locations = locator.get("locations", {})
    return (
        item["total_progression"] if item["total_progression"] is not None else 2,
        locator["href"],
        locations.get("progression", 2),
        locations.get("position", math.inf),
        json.dumps(locator, sort_keys=True),
        item["id"],
        item["owner"],
    )


def library_reading_data(
    session: Session, tenant_id: UUID, user_id: UUID, book_ids: list[UUID]
) -> dict:
    """Batch the library's summaries rather than querying once per book."""
    if not book_ids:
        return {}
    counts = dict(
        session.execute(
            visible_annotations(tenant_id, user_id)
            .with_only_columns(Annotation.book_id, func.count())
            .where(Annotation.book_id.in_(book_ids))
            .group_by(Annotation.book_id)
        ).all()
    )
    positions = dict(
        session.execute(
            select(Position.book_id, Position.total_progression)
            .join(Book, Book.id == Position.book_id)
            .where(
                Book.tenant_id == tenant_id,
                Position.user_id == user_id,
                Position.deleted_at.is_(None),
                Position.book_id.in_(book_ids),
            )
        ).all()
    )
    return {
        str(book_id): {
            "count": counts.get(book_id, 0),
            "progress": positions.get(book_id),
        }
        for book_id in book_ids
    }


def ink_color(value: str | None) -> str:
    # SVG paint accepts URLs as well as colors. Only pass names and hex through;
    # opaque client palette names still appear as text alongside the swatch.
    if value and re.fullmatch(
        r"(?:[a-zA-Z]+|#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8}))", value
    ):
        return value
    return "yellow"


def _number(value, default: float, maximum: float) -> float:
    return (
        float(value)
        if type(value) in (int, float) and 0 < value <= maximum and math.isfinite(value)
        else default
    )


def ink_preview(item: dict) -> dict:
    """§6's centered, uniform page transform into a bounded 320 × 240 box."""
    layout = item.get("layout")
    aspect = _number(
        layout.get("aspect_ratio") if isinstance(layout, dict) else None, 1, 10
    )
    if not 0.1 < aspect < 10:
        aspect = 1
    width = min(320, 240 * aspect)
    height = width / aspect
    dx, dy = (320 - width) / 2, (240 - height) / 2
    strokes = []
    raw_strokes = item.get("strokes")
    if not isinstance(raw_strokes, list):
        raw_strokes = []
    for stroke in raw_strokes:
        # Stored/legacy data may predate validation; discard the whole bad stroke.
        if (
            not isinstance(stroke, list)
            or len(stroke) < 2
            or len(stroke) % 2
            or any(type(n) is not int or not 0 <= n <= 10000 for n in stroke)
        ):
            continue
        points = [
            (round(dx + x / 10000 * width, 4), round(dy + y / 10000 * height, 4))
            for x, y in zip(stroke[::2], stroke[1::2], strict=True)
        ]
        strokes.append(
            {
                "points": " ".join(f"{x},{y}" for x, y in points),
                "dot": points[0] if len(points) == 1 else None,
            }
        )
    stroke_width = _number(item.get("width"), 0.03, 0.25) * width
    return {
        "strokes": strokes,
        "width": round(stroke_width, 4),
        "radius": round(stroke_width / 2, 4),
        "opacity": _number(item.get("opacity"), 0.35, 1),
        "color": ink_color(item.get("color")),
    }
