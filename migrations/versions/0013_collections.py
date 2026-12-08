"""Add private collections and ordered memberships.

Revision ID: 0013_collections
Revises: 0012_device_library
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013_collections"
down_revision = "0012_device_library"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "collections",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.Text()),
        sa.Column("name_key", sa.Text()),
        sa.Column("field_meta", postgresql.JSONB(none_as_null=True)),
        sa.Column(
            "members_rev", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_collections_user_id_rev", "collections", ["user_id", "rev"])
    op.create_index(
        "uq_collections_live_name",
        "collections",
        ["user_id", "name_key"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_table(
        "collection_members",
        sa.Column("user_id", sa.Uuid(), primary_key=True),
        sa.Column("collection_id", sa.Uuid(), primary_key=True),
        sa.Column("book_id", sa.Uuid(), sa.ForeignKey("books.id"), primary_key=True),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Text(collation="C")),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["user_id", "collection_id"], ["collections.user_id", "collections.id"]
        ),
    )
    op.create_index(
        "ix_collection_members_user_id_rev", "collection_members", ["user_id", "rev"]
    )
    op.create_index(
        "ix_collection_members_order",
        "collection_members",
        ["user_id", "collection_id", "position", "book_id"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index("ix_collection_members_book_id", "collection_members", ["book_id"])


def downgrade() -> None:
    op.drop_table("collection_members")
    op.drop_table("collections")
