"""Add per-user annotations and book states

Revision ID: 0005_annotations
Revises: 0004_positions
Create Date: 2026-12-05 18:03:00.952069
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_annotations"
down_revision: str | Sequence[str] | None = "0004_positions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "annotations",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column(
            "locator",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("total_progression", sa.Double(), nullable=True),
        sa.Column("file_sha256", sa.CHAR(length=64), nullable=True),
        sa.Column("color", sa.Text(), nullable=True),
        sa.Column("style", sa.Text(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column(
            "client_data",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "field_meta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("created_device_id", sa.Uuid(), nullable=True),
        sa.Column("client_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('highlight', 'note', 'bookmark')",
            name=op.f("ck_annotations_kind"),
        ),
        sa.ForeignKeyConstraint(
            ["book_id"], ["books.id"], name=op.f("fk_annotations_book_id_books")
        ),
        sa.ForeignKeyConstraint(
            ["created_device_id", "user_id"],
            ["devices.id", "devices.user_id"],
            name=op.f("fk_annotations_created_device_id_devices"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_annotations_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "id", name=op.f("pk_annotations")),
    )
    op.create_index("ix_annotations_book_id", "annotations", ["book_id"], unique=False)
    op.create_index(
        "ix_annotations_user_id_book_id",
        "annotations",
        ["user_id", "book_id"],
        unique=False,
    )
    op.create_index(
        "ix_annotations_user_id_rev", "annotations", ["user_id", "rev"], unique=False
    )
    op.create_table(
        "book_states",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("favorite", sa.Boolean(), nullable=True),
        sa.Column(
            "field_meta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["book_id"], ["books.id"], name=op.f("fk_book_states_book_id_books")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_book_states_user_id_users")
        ),
        sa.PrimaryKeyConstraint("user_id", "book_id", name=op.f("pk_book_states")),
    )
    op.create_index(
        "ix_book_states_user_id_rev", "book_states", ["user_id", "rev"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_book_states_user_id_rev", table_name="book_states")
    op.drop_table("book_states")
    op.drop_index("ix_annotations_user_id_rev", table_name="annotations")
    op.drop_index("ix_annotations_user_id_book_id", table_name="annotations")
    op.drop_index("ix_annotations_book_id", table_name="annotations")
    op.drop_table("annotations")
