import secrets
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from booksync.db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    username: Mapped[str] = mapped_column(Text)
    password_hash: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_state: Mapped["SyncState"] = relationship(cascade="all, delete-orphan")

    __table_args__ = (
        Index("uq_users_username_lower", func.lower(username), unique=True),
    )

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        # Keep this invariant for every ORM user creation, including CLI callers.
        if "sync_state" not in kwargs:
            self.sync_state = SyncState()


class SyncState(Base):
    __tablename__ = "sync_state"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    head_rev: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    min_valid_rev: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    epoch: Mapped[str] = mapped_column(Text, default=lambda: secrets.token_hex(16))


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(Text)
    platform: Mapped[str] = mapped_column(Text)
    client_version: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_pull_rev: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("id", "user_id"),
        CheckConstraint(
            "platform IN ('ios', 'android', 'web', 'agent', 'other')", name="platform"
        ),
    )


class Token(Base):
    __tablename__ = "tokens"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    device_id: Mapped[UUID] = mapped_column(index=True)
    kind: Mapped[str] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    prefix: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        CheckConstraint("kind IN ('device', 'api')", name="kind"),
        CheckConstraint("octet_length(token_hash) = 32", name="hash_length"),
        CheckConstraint("length(prefix) = 8", name="prefix_length"),
        CheckConstraint("scopes <@ ARRAY['read', 'write']::text[]", name="scopes"),
    )
