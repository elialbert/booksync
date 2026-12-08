"""Private ordered collections; membership revisions share the global feed."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    DateTime,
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


class Collection(Base):
    __tablename__ = "collections"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    id: Mapped[UUID] = mapped_column(primary_key=True)
    rev: Mapped[int] = mapped_column(BigInteger)
    name: Mapped[str | None] = mapped_column(Text)
    name_key: Mapped[str | None] = mapped_column(Text)
    field_meta: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    members_rev: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_collections_user_id_rev", "user_id", "rev"),
        Index(
            "uq_collections_live_name",
            "user_id",
            "name_key",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )


class CollectionMember(Base):
    __tablename__ = "collection_members"

    user_id: Mapped[UUID] = mapped_column(primary_key=True)
    collection_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id"), primary_key=True)
    rev: Mapped[int] = mapped_column(BigInteger)
    position: Mapped[str | None] = mapped_column(Text(collation="C"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "collection_id"], ["collections.user_id", "collections.id"]
        ),
        Index("ix_collection_members_user_id_rev", "user_id", "rev"),
        Index(
            "ix_collection_members_order",
            "user_id",
            "collection_id",
            "position",
            "book_id",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("ix_collection_members_book_id", "book_id"),
    )
