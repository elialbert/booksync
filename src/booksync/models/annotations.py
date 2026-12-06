"""Per-user annotations and flags on the shared library."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class BookState(Base):
    __tablename__ = "book_states"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id"), primary_key=True)
    rev: Mapped[int] = mapped_column(BigInteger)
    favorite: Mapped[bool | None] = mapped_column(Boolean)
    field_meta: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_book_states_user_id_rev", "user_id", "rev"),
        Index("ix_book_states_book_id", "book_id"),
    )


class Annotation(Base):
    __tablename__ = "annotations"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id"))
    kind: Mapped[str | None] = mapped_column(Text)
    rev: Mapped[int] = mapped_column(BigInteger)
    locator: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    total_progression: Mapped[float | None] = mapped_column(Double)
    file_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    color: Mapped[str | None] = mapped_column(Text)
    style: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    strokes: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    opacity: Mapped[float | None] = mapped_column(Double)
    width: Mapped[float | None] = mapped_column(Double)
    layout: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    client_data: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    field_meta: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    created_device_id: Mapped[UUID | None]
    client_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(
            "kind IN ('highlight', 'note', 'bookmark', 'ink')", name="kind"
        ),
        ForeignKeyConstraint(
            ["created_device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        Index("ix_annotations_book_id", "book_id"),
        Index("ix_annotations_user_id_rev", "user_id", "rev"),
        Index("ix_annotations_user_id_book_id", "user_id", "book_id"),
    )
