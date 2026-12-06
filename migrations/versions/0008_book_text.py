"""Store searchable EPUB text once per blob."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008_book_text"
down_revision = "0007_resumable_uploads"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "book_text",
        sa.Column(
            "blob_sha256",
            sa.CHAR(64),
            sa.ForeignKey("blobs.sha256", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("spine_index", sa.Integer(), nullable=False),
        sa.Column("href", sa.Text(), nullable=False),
        sa.Column("char_start", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "tsv",
            postgresql.TSVECTOR(),
            sa.Computed("to_tsvector('english', text)", persisted=True),
            nullable=False,
        ),
    )
    op.create_index("ix_book_text_tsv", "book_text", ["tsv"], postgresql_using="gin")


def downgrade():
    op.drop_table("book_text")
