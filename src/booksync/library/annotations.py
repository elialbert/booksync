from datetime import datetime
from string import punctuation
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.errors import ApiError
from booksync.library.books import get_book
from booksync.models import Annotation, Book
from booksync.sync.entities import rest_annotation
from booksync.sync.rest import base_revision, rest_write
from booksync.sync.revisions import locked_tenant_id


def get_annotation(
    session: Session,
    user_id: UUID,
    annotation_id: UUID,
    *,
    tenant_id: UUID | None = None,
) -> Annotation:
    if tenant_id is not None:
        row = session.scalar(
            select(Annotation)
            .join(Book, Book.id == Annotation.book_id)
            .where(
                Annotation.user_id == user_id,
                Annotation.id == annotation_id,
                Annotation.deleted_at.is_(None),
                Book.tenant_id == tenant_id,
            )
        )
    else:
        row = session.get(Annotation, (user_id, annotation_id))
    if row is None or row.deleted_at is not None:
        raise ApiError(404, "not_found", "Not found", "Annotation not found")
    return row


def edit_annotation(
    session: Session,
    user_id: UUID,
    device_id: UUID,
    annotation_id: UUID,
    fields: dict,
    if_match: str | None,
    *,
    book_id: UUID | None = None,
    delete: bool = False,
) -> dict | None:
    tenant_id = locked_tenant_id(session, user_id)
    if book_id is not None:
        get_book(session, tenant_id, book_id)
        row = session.get(Annotation, (user_id, annotation_id))
        current = rest_annotation(row) if row and row.deleted_at is None else {}
    else:
        row = get_annotation(session, user_id, annotation_id)
        current = rest_annotation(row)
    base = base_revision(if_match, row.rev if row else 0)
    rest_write(
        session,
        user_id,
        tenant_id,
        device_id,
        current,
        base_rev=base,
        type="annotation",
        action="delete" if delete else "upsert",
        id=annotation_id,
        book_id=book_id,
        fields=fields,
    )
    session.commit()
    if delete:
        return None
    return rest_annotation(get_annotation(session, user_id, annotation_id))


def create_annotation(
    session: Session,
    user_id: UUID,
    device_id: UUID,
    book_id: UUID,
    fields: dict,
    if_match: str | None,
) -> dict:
    try:
        annotation_id = UUID(str(fields["id"])) if "id" in fields else uuid4()
    except ValueError as exc:
        raise ApiError(
            422, "validation_failed", "Invalid id", "Invalid annotation id"
        ) from exc
    return edit_annotation(
        session,
        user_id,
        device_id,
        annotation_id,
        {key: value for key, value in fields.items() if key != "id"},
        if_match,
        book_id=book_id,
    )


def markdown_title(title: str) -> str:
    return "".join(
        "\\" + char if char in punctuation else char for char in " ".join(title.split())
    )


def list_annotations(
    session: Session,
    user_id: UUID,
    tenant_id: UUID,
    *,
    book_id: UUID | None = None,
    kind: str | None = None,
    q: str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    markdown: bool = False,
) -> dict | str:
    book = get_book(session, tenant_id, book_id) if book_id is not None else None
    statement = select(Annotation).where(
        Annotation.user_id == user_id,
        Annotation.deleted_at.is_(None),
        Annotation.book_id.in_(select(Book.id).where(Book.tenant_id == tenant_id)),
    )
    if book_id is not None:
        statement = statement.where(Annotation.book_id == book_id)
    if kind is not None:
        statement = statement.where(Annotation.kind == kind)
    if q:
        pattern = (
            "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        )
        statement = statement.where(
            or_(
                Annotation.note.ilike(pattern, escape="\\"),
                Annotation.locator["text"]["highlight"].astext.ilike(
                    pattern, escape="\\"
                ),
            )
        )
    progression = func.coalesce(Annotation.total_progression, 2.0)
    filters = {
        "user_id": str(user_id),
        "book_id": str(book_id) if book_id else None,
        "kind": kind,
        "q": q,
    }
    if page_token is not None:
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
            annotation_id = UUID(token["id"])
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ApiError(
                400, "bad_request", "Bad request", "Invalid page token"
            ) from exc
        statement = statement.where(
            tuple_(progression, Annotation.created_at, Annotation.id)
            > tuple_(progress, created, annotation_id)
        )
    statement = statement.order_by(progression, Annotation.created_at, Annotation.id)
    rows = list(session.scalars(statement if markdown else statement.limit(limit + 1)))
    if markdown:
        blocks = [f"# {markdown_title(book.title)}"] if book else []
        for row in rows:
            quote = row.locator.get("text", {}).get("highlight")
            blocks.append(
                f"## {markdown_title(row.title or row.kind.title())}\n\n"
                + "\n\n".join(
                    part
                    for part in (
                        "\n".join("> " + line for line in quote.splitlines())
                        if quote
                        else None,
                        row.note,
                        f"Ink: {markdown_title(row.color)}, "
                        f"{len(row.strokes)} stroke(s)"
                        if row.kind == "ink"
                        else None,
                        f"Location: {row.locator['href']}",
                    )
                    if part
                )
            )
        return "\n\n".join(blocks) + "\n"
    next_token = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_token = encode_page_token(
            {
                "filters": filters,
                "progression": last.total_progression
                if last.total_progression is not None
                else 2.0,
                "created_at": last.created_at.isoformat(),
                "id": str(last.id),
            }
        )
    return {
        "items": [rest_annotation(row) for row in rows[:limit]],
        "next_page_token": next_token,
    }
