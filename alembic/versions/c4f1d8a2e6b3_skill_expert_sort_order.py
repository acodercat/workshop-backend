"""skill.sort_order, expert.sort_order: the catalogue order operators set

Additive: ``NOT NULL DEFAULT 0`` is a metadata-only change on Postgres 11+,
so neither table is rewritten, and old code that does not read the columns
runs on unchanged — the revision and the backend deploy in either order.

Revision ID: c4f1d8a2e6b3
Revises: 5d18f1186497
Create Date: 2026-12-08 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4f1d8a2e6b3"
down_revision: str | Sequence[str] | None = "5d18f1186497"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("skill", "expert"):
        op.add_column(
            table,
            sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        )


def downgrade() -> None:
    for table in ("expert", "skill"):
        op.drop_column(table, "sort_order")
