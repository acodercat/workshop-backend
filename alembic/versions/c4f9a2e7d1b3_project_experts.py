"""project experts: the shortlist a member picks one from for a task

Additive: a backend that does not read ``project.experts`` is unaffected.

Revision ID: c4f9a2e7d1b3
Revises: b3e8d1f4a7c2
Create Date: 2026-12-08 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c4f9a2e7d1b3"
down_revision: str | Sequence[str] | None = "b3e8d1f4a7c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project",
        sa.Column(
            "experts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("project", "experts")
