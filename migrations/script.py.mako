<%!
import json


def python_literal(value):
    return "None" if value is None else json.dumps(value)
%>\
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}
"""

from collections.abc import Sequence

import sqlalchemy as sa  # noqa: F401
from alembic import op  # noqa: F401
% if imports:
${imports}
% endif

revision: str = ${python_literal(up_revision)}
down_revision: str | Sequence[str] | None = ${python_literal(down_revision)}
branch_labels: str | Sequence[str] | None = ${python_literal(branch_labels)}
depends_on: str | Sequence[str] | None = ${python_literal(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
