"""Device-local desired residency and observations, independent of sync feeds."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class LibraryKey:
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    device_id: Mapped[UUID] = mapped_column(primary_key=True)
    book_id: Mapped[UUID] = mapped_column(primary_key=True)


def library_constraints():
    return (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "book_id"],
            ["books.tenant_id", "books.id"],
            ondelete="CASCADE",
        ),
    )


class DeviceLibraryIntent(LibraryKey, Base):
    __tablename__ = "device_library_intents"
    desired_state: Mapped[str | None] = mapped_column(Text)
    rev: Mapped[int] = mapped_column(BigInteger)
    actor: Mapped[str] = mapped_column(Text)
    actor_device_id: Mapped[UUID]
    actor_token_id: Mapped[UUID]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        *library_constraints(),
        CheckConstraint("desired_state IN ('pinned', 'evicted')", name="state"),
        CheckConstraint("actor IN ('user', 'agent')", name="actor"),
        Index(
            "ix_device_library_intents_rev", "user_id", "tenant_id", "device_id", "rev"
        ),
    )


class DeviceLibraryReport(LibraryKey, Base):
    __tablename__ = "device_library_reports"
    observation_seq: Mapped[int] = mapped_column(BigInteger)
    present: Mapped[bool] = mapped_column(Boolean)
    file_sha256: Mapped[str | None] = mapped_column(Text)
    desired_rev: Mapped[int] = mapped_column(BigInteger)
    outcome: Mapped[str] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        *library_constraints(),
        CheckConstraint("observation_seq > 0 AND desired_rev >= 0", name="revisions"),
    )


class DeviceLibraryActivity(Base):
    __tablename__ = "device_library_activity"
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    seq: Mapped[int] = mapped_column(BigInteger)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"))
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    device_id: Mapped[UUID]
    book_id: Mapped[UUID]
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    __table_args__ = (
        *library_constraints(),
        UniqueConstraint("device_id", "seq"),
        Index("ix_device_library_activity_retention", "created_at"),
    )


class RequestBudget(Base):
    __tablename__ = "request_budgets"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    window: Mapped[int] = mapped_column(BigInteger)
    count: Mapped[int] = mapped_column(BigInteger)
