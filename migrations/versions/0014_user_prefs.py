"""Add private user preferences.

Revision ID: 0014_user_prefs
Revises: 0013_collections
"""

import sqlalchemy as sa
from alembic import op

revision = "0014_user_prefs"
down_revision = "0013_collections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_prefs",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("scope", sa.Text(), primary_key=True),
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("value", sa.JSON(none_as_null=True)),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["device_id", "user_id"], ["devices.id", "devices.user_id"]
        ),
        sa.CheckConstraint(
            "(deleted_at IS NULL) = (value IS NOT NULL)",
            name=op.f("ck_user_prefs_payload"),
        ),
    )
    op.create_index("ix_user_prefs_user_id_rev", "user_prefs", ["user_id", "rev"])


def downgrade() -> None:
    op.drop_table("user_prefs")
