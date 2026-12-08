"""Add agent credentials and device library state

Revision ID: 0012_device_library
Revises: 0011_ink_annotations
Create Date: 2026-12-07 20:19:46.052707
"""

from collections.abc import Sequence

import sqlalchemy as sa  # noqa: F401
from alembic import op  # noqa: F401
from sqlalchemy.dialects import postgresql

revision: str = "0012_device_library"
down_revision: str | Sequence[str] | None = "0011_ink_annotations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_tokens_kind"), "tokens", type_="check")
    op.create_check_constraint(
        op.f("ck_tokens_kind"), "tokens", "kind IN ('device', 'api', 'agent')"
    )

    op.create_table(
        "request_budgets",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("window", sa.BigInteger(), nullable=False),
        sa.Column("count", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_request_budgets")),
    )
    op.create_table(
        "device_library_activity",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["device_id", "user_id"],
            ["devices.id", "devices.user_id"],
            name=op.f("fk_device_library_activity_device_id_devices"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "book_id"],
            ["books.tenant_id", "books.id"],
            name=op.f("fk_device_library_activity_tenant_id_books"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_device_library_activity_tenant_id_tenants"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_device_library_activity_user_id_users"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_device_library_activity")),
        sa.UniqueConstraint(
            "device_id", "seq", name=op.f("uq_device_library_activity_device_id")
        ),
    )
    op.create_index(
        "ix_device_library_activity_retention",
        "device_library_activity",
        ["created_at"],
        unique=False,
    )
    op.create_table(
        "device_library_intents",
        sa.Column("desired_state", sa.Text(), nullable=True),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("actor_device_id", sa.Uuid(), nullable=False),
        sa.Column("actor_token_id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "actor IN ('user', 'agent')", name=op.f("ck_device_library_intents_actor")
        ),
        sa.CheckConstraint(
            "desired_state IN ('pinned', 'evicted')",
            name=op.f("ck_device_library_intents_state"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id", "user_id"],
            ["devices.id", "devices.user_id"],
            name=op.f("fk_device_library_intents_device_id_devices"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "book_id"],
            ["books.tenant_id", "books.id"],
            name=op.f("fk_device_library_intents_tenant_id_books"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_device_library_intents_tenant_id_tenants"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_device_library_intents_user_id_users"),
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "tenant_id",
            "device_id",
            "book_id",
            name=op.f("pk_device_library_intents"),
        ),
    )
    op.create_index(
        "ix_device_library_intents_rev",
        "device_library_intents",
        ["user_id", "tenant_id", "device_id", "rev"],
        unique=False,
    )
    op.create_table(
        "device_library_reports",
        sa.Column("observation_seq", sa.BigInteger(), nullable=False),
        sa.Column("present", sa.Boolean(), nullable=False),
        sa.Column("file_sha256", sa.Text(), nullable=True),
        sa.Column("desired_rev", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("book_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "observation_seq > 0 AND desired_rev >= 0",
            name=op.f("ck_device_library_reports_revisions"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id", "user_id"],
            ["devices.id", "devices.user_id"],
            name=op.f("fk_device_library_reports_device_id_devices"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "book_id"],
            ["books.tenant_id", "books.id"],
            name=op.f("fk_device_library_reports_tenant_id_books"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_device_library_reports_tenant_id_tenants"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_device_library_reports_user_id_users"),
        ),
        sa.PrimaryKeyConstraint(
            "user_id",
            "tenant_id",
            "device_id",
            "book_id",
            name=op.f("pk_device_library_reports"),
        ),
    )
    op.add_column(
        "devices",
        sa.Column(
            "library_management_supported",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )
    op.add_column(
        "devices",
        sa.Column(
            "library_last_reported_at", sa.DateTime(timezone=True), nullable=True
        ),
    )
    op.add_column(
        "devices",
        sa.Column(
            "library_report_generation",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "devices",
        sa.Column(
            "library_activity_seq",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    # Preserve credential identities/digests, but revoke agents on rollback:
    # converting a live agent into an API token would grant token-list access.
    op.execute(
        "UPDATE tokens SET kind = 'api', "
        "revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP) WHERE kind = 'agent'"
    )
    op.drop_constraint(op.f("ck_tokens_kind"), "tokens", type_="check")
    op.create_check_constraint(
        op.f("ck_tokens_kind"), "tokens", "kind IN ('device', 'api')"
    )

    op.drop_column("devices", "library_activity_seq")
    op.drop_column("devices", "library_report_generation")
    op.drop_column("devices", "library_last_reported_at")
    op.drop_column("devices", "library_management_supported")
    op.drop_table("device_library_reports")
    op.drop_index("ix_device_library_intents_rev", table_name="device_library_intents")
    op.drop_table("device_library_intents")
    op.drop_index(
        "ix_device_library_activity_retention", table_name="device_library_activity"
    )
    op.drop_table("device_library_activity")
    op.drop_table("request_budgets")
