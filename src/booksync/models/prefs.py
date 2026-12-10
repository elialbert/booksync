"""Private user preferences; revisions share the global feed."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class UserPref(Base):
    __tablename__ = "user_prefs"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    scope: Mapped[str] = mapped_column(Text, primary_key=True)
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    rev: Mapped[int] = mapped_column(BigInteger)
    # JSON, not JSONB: values are opaque, and JSONB would rewrite their numbers.
    value: Mapped[object | None] = mapped_column(JSON(none_as_null=True))
    device_id: Mapped[UUID]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        CheckConstraint("(deleted_at IS NULL) = (value IS NOT NULL)", name="payload"),
        Index("ix_user_prefs_user_id_rev", "user_id", "rev"),
    )
