from sqlalchemy import CHAR, Computed, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from booksync.db import Base


class BookText(Base):
    __tablename__ = "book_text"

    blob_sha256: Mapped[str] = mapped_column(
        CHAR(64), ForeignKey("blobs.sha256", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(primary_key=True)
    spine_index: Mapped[int]
    href: Mapped[str] = mapped_column(Text)
    char_start: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english', text)", persisted=True)
    )

    __table_args__ = (Index("ix_book_text_tsv", "tsv", postgresql_using="gin"),)
