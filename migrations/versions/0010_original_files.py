"""Allow multiple Kindle originals and exactly one EPUB rendition per book."""

import sqlalchemy as sa
from alembic import op

revision = "0010_original_files"
down_revision = "0009_tenants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_book_files_role"), "book_files", type_="check")
    op.create_check_constraint(
        op.f("ck_book_files_role"), "book_files", "role IN ('epub', 'original')"
    )
    op.create_index(
        "uq_book_files_epub",
        "book_files",
        ["book_id"],
        unique=True,
        postgresql_where=sa.text("role = 'epub'"),
    )


def downgrade() -> None:
    # Refuse lossy downgrade until originals have been purged explicitly.
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM book_files WHERE role = 'original') THEN
                RAISE EXCEPTION 'Purge original files before downgrading';
            END IF;
        END $$;
    """)
    op.drop_index("uq_book_files_epub", table_name="book_files")
    op.drop_constraint(op.f("ck_book_files_role"), "book_files", type_="check")
    op.create_check_constraint(
        op.f("ck_book_files_role"), "book_files", "role = 'epub'"
    )
