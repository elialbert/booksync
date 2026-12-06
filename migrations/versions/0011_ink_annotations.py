"""Add page-anchored ink annotation payloads."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011_ink_annotations"
down_revision = "0010_original_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("strokes", "layout"):
        op.add_column(
            "annotations", sa.Column(name, postgresql.JSONB(none_as_null=True))
        )
    for name in ("opacity", "width"):
        op.add_column("annotations", sa.Column(name, sa.Double()))
    op.drop_constraint(op.f("ck_annotations_kind"), "annotations", type_="check")
    op.create_check_constraint(
        op.f("ck_annotations_kind"),
        "annotations",
        "kind IN ('highlight', 'note', 'bookmark', 'ink')",
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM annotations WHERE kind = 'ink') THEN
                RAISE EXCEPTION 'Delete ink annotations before downgrading';
            END IF;
        END $$;
    """)
    op.drop_constraint(op.f("ck_annotations_kind"), "annotations", type_="check")
    op.create_check_constraint(
        op.f("ck_annotations_kind"),
        "annotations",
        "kind IN ('highlight', 'note', 'bookmark')",
    )
    for name in ("layout", "width", "opacity", "strokes"):
        op.drop_column("annotations", name)
