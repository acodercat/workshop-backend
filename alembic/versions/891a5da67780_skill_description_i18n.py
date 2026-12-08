"""skill: per-locale picker copy

``skill.description_i18n`` — ``{locale: text}``, as ``display_name_i18n``
beside ``display_name``. Read from a bundle's ``SKILL.md``
``metadata.description`` map. ``skill.description`` stays the bundle's
own trigger text, which the worker shows the model; only the skills
picker reads this map.

Additive and nullable, so existing skills read as before (the column's
text for every locale) and the revision and the backend using it deploy
in either order. Plain DDL: a nullable column without a default does not
rewrite the table.

Revision ID: 891a5da67780
Revises: a9aa40dd747b
Create Date: 2026-12-08 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "891a5da67780"
down_revision: str | Sequence[str] | None = "a9aa40dd747b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "skill",
        sa.Column(
            "description_i18n",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("skill", "description_i18n")
