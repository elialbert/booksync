from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CHAR,
    BigInteger,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class Position(Base):
    __tablename__ = "positions"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id"), primary_key=True)
    rev: Mapped[int] = mapped_column(BigInteger)
    locator: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    total_progression: Mapped[float | None] = mapped_column(Double)
    file_sha256: Mapped[str | None] = mapped_column(CHAR(64))
    device_id: Mapped[UUID | None]
    client_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        Index("ix_positions_user_id_rev", "user_id", "rev"),
        Index("ix_positions_book_id", "book_id"),
    )


class DevicePosition(Base):
    __tablename__ = "device_positions"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    book_id: Mapped[UUID] = mapped_column(ForeignKey("books.id"), primary_key=True)
    device_id: Mapped[UUID] = mapped_column(primary_key=True)
    locator: Mapped[dict] = mapped_column(JSONB)
    total_progression: Mapped[float | None] = mapped_column(Double)
    file_sha256: Mapped[str] = mapped_column(CHAR(64))
    client_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
    )


class AppliedOp(Base):
    __tablename__ = "applied_ops"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    op_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    payload_hash: Mapped[bytes] = mapped_column(LargeBinary)
    rev: Mapped[int | None] = mapped_column(BigInteger)
    result: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("octet_length(payload_hash) = 32", name="hash_length"),
    )
