"""Tenants, teams and teammate visibility tombstones."""

import sqlalchemy as sa
from alembic import op

revision = "0009_tenants"
down_revision = "0008_book_text"
branch_labels = None
depends_on = None

TENANT_TABLES = ("users", "books", "book_files", "uploads", "applied_ops")


def upgrade():
    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "team_reseed_epoch",
            sa.BigInteger(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenants")),
    )
    op.create_index(
        "uq_tenants_name_lower", "tenants", [sa.text("lower(name)")], unique=True
    )
    op.create_table(
        "team_visibility_tombstones",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("rev", sa.BigInteger(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_team_visibility_tombstones_tenant_id_tenants"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_team_visibility_tombstones_user_id_users"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "user_id", name=op.f("pk_team_visibility_tombstones")
        ),
    )
    op.create_index(
        "ix_team_visibility_tombstones_tenant_id_rev",
        "team_visibility_tombstones",
        ["tenant_id", "rev"],
    )

    for table in TENANT_TABLES:
        op.add_column(table, sa.Column("tenant_id", sa.Uuid(), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "share_with_team",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )

    # Backfill: one shared "household" tenant if any tenant-scoped row exists.
    # Plain SQL so offline (--sql) migrations work too.
    exists = " OR ".join(f"EXISTS (SELECT 1 FROM {t})" for t in TENANT_TABLES)
    op.execute(
        "INSERT INTO tenants (id, name, team_reseed_epoch) "
        f"SELECT gen_random_uuid(), 'household', 1 WHERE {exists}"
    )
    for table in TENANT_TABLES:
        op.execute(
            f"UPDATE {table} SET tenant_id = "
            "(SELECT id FROM tenants WHERE name = 'household')"
        )

    for table in TENANT_TABLES:
        op.alter_column(table, "tenant_id", nullable=False)
        if table != "book_files":
            op.create_foreign_key(
                op.f(f"fk_{table}_tenant_id_tenants"),
                table,
                "tenants",
                ["tenant_id"],
                ["id"],
            )

    op.create_index(op.f("ix_users_tenant_id"), "users", ["tenant_id"])

    op.drop_index(op.f("ix_books_rev"), table_name="books")
    op.create_index("ix_books_tenant_id_rev", "books", ["tenant_id", "rev"])
    op.create_unique_constraint(
        op.f("uq_books_tenant_id"), "books", ["tenant_id", "id"]
    )

    op.drop_constraint(
        op.f("fk_book_files_book_id_books"), "book_files", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_book_files_tenant_id_books"),
        "book_files",
        "books",
        ["tenant_id", "book_id"],
        ["tenant_id", "id"],
    )
    op.drop_constraint(op.f("uq_book_files_blob_sha256"), "book_files", type_="unique")
    op.create_unique_constraint(
        op.f("uq_book_files_tenant_id"), "book_files", ["tenant_id", "blob_sha256"]
    )
    op.create_index(op.f("ix_book_files_blob_sha256"), "book_files", ["blob_sha256"])

    op.create_index("ix_positions_book_id", "positions", ["book_id"])


def downgrade():
    owners = " UNION ".join(f"SELECT tenant_id FROM {t}" for t in TENANT_TABLES)
    op.execute(
        f"""
        DO $$
        BEGIN
            IF (SELECT count(*) FROM ({owners}) AS owners) > 1 THEN
                RAISE EXCEPTION 'Refusing to downgrade: more than one tenant '
                    'owns data; merging tenants would expose isolated libraries.';
            END IF;
            IF EXISTS (
                SELECT 1 FROM book_files GROUP BY blob_sha256 HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION 'Refusing to downgrade: book_files has '
                    'duplicate blob_sha256 values.';
            END IF;
        END $$
        """
    )

    op.drop_index("ix_positions_book_id", table_name="positions")

    op.drop_index(op.f("ix_book_files_blob_sha256"), table_name="book_files")
    op.drop_constraint(op.f("uq_book_files_tenant_id"), "book_files", type_="unique")
    op.create_unique_constraint(
        op.f("uq_book_files_blob_sha256"), "book_files", ["blob_sha256"]
    )
    op.drop_constraint(
        op.f("fk_book_files_tenant_id_books"), "book_files", type_="foreignkey"
    )
    op.create_foreign_key(
        op.f("fk_book_files_book_id_books"),
        "book_files",
        "books",
        ["book_id"],
        ["id"],
    )

    op.drop_constraint(op.f("uq_books_tenant_id"), "books", type_="unique")
    op.drop_index("ix_books_tenant_id_rev", table_name="books")
    op.create_index(op.f("ix_books_rev"), "books", ["rev"])

    op.drop_index(op.f("ix_users_tenant_id"), table_name="users")
    for table in reversed(TENANT_TABLES):
        if table != "book_files":
            op.drop_constraint(
                op.f(f"fk_{table}_tenant_id_tenants"), table, type_="foreignkey"
            )
        op.drop_column(table, "tenant_id")
    op.drop_column("users", "share_with_team")

    op.drop_table("team_visibility_tombstones")
    op.drop_index("uq_tenants_name_lower", table_name="tenants")
    op.drop_table("tenants")

    # New epoch so clients discard tenant-scoped 4-part cursors cleanly.
    op.execute(
        "UPDATE sync_state SET epoch = md5(random()::text || clock_timestamp()::text)"
    )
