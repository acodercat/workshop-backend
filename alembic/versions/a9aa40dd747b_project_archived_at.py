"""project.archived_at: an owner can archive a project and restore it

NULL, as for every existing row, is a project in use. An archived project
keeps what it holds; nothing new goes into it until it is restored.

One nullable column: nothing existing reads it, so the revision and the
backend that uses it deploy in either order, and Postgres adds it without
rewriting the table.

Revision ID: a9aa40dd747b
Revises: d2edddec854d
Create Date: 2026-12-08 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9aa40dd747b"
down_revision: str | Sequence[str] | None = "d2edddec854d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project",
        sa.Column("archived_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("project", "archived_at")
