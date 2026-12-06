"""Null purged book payloads and index book-state purge lookups."""

import sqlalchemy as sa
from alembic import op

revision = "0006_tombstones"
down_revision = "0005_annotations"
branch_labels = None
depends_on = None


def upgrade():
    for column in ("title", "sort_title"):
        op.alter_column("books", column, existing_type=sa.Text(), nullable=True)
    op.create_index("ix_book_states_book_id", "book_states", ["book_id"])


def downgrade():
    op.drop_index("ix_book_states_book_id", table_name="book_states")
    for column in ("title", "sort_title"):
        op.execute(sa.text(f"UPDATE books SET {column} = '' WHERE {column} IS NULL"))
        op.alter_column("books", column, existing_type=sa.Text(), nullable=False)
