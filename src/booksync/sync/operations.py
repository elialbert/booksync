from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.models import Book, BookFile


class Operation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op_id: UUID
    type: str
    action: str
    base_rev: int = Field(strict=True, ge=0)
    id: UUID | None = None
    collection_id: UUID | None = None
    book_id: UUID | None = None
    book: dict | None = None
    fields: dict = Field(default_factory=dict)


def invalid_op(code: str = "validation_failed") -> ApiError:
    return ApiError(422, code, "Invalid operation", "Invalid sync operation")


def reject_unknown(fields: dict, allowed) -> None:
    unknown = fields.keys() - set(allowed)
    if unknown:
        raise ApiError(
            422,
            "unknown_field",
            "Unknown field",
            "Unknown operation or editable field",
            errors=[{"path": key, "code": "unknown_field"} for key in sorted(unknown)],
        )


def validation_failure(error: ValidationError) -> ApiError:
    if any(item["type"] == "extra_forbidden" for item in error.errors()):
        return invalid_op("unknown_field")
    return invalid_op()


def resolve_book(session: Session, tenant_id: UUID, op: Operation) -> Book | None:
    """Resolve an op's book strictly inside the caller's tenant.

    A `book_id` of another tenant returns None (reported as `gone`, the same as a
    purged book), and a hash only matches the caller's tenant library.
    """
    if op.book_id is not None:
        return session.scalar(
            select(Book).where(Book.id == op.book_id, Book.tenant_id == tenant_id)
        )
    if op.book is None:
        raise invalid_op()
    sha256 = op.book.get("sha256")
    if (
        not isinstance(sha256, str)
        or len(sha256) != 64
        or any(char not in "0123456789abcdefABCDEF" for char in sha256)
    ):
        raise invalid_op()
    book = session.scalar(
        select(Book)
        .join(BookFile)
        .where(
            BookFile.tenant_id == tenant_id,
            Book.tenant_id == tenant_id,
            BookFile.blob_sha256 == sha256.lower(),
        )
    )
    if book is None:
        raise ApiError(404, "book_not_found", "Book not found", "Upload the book first")
    return book
