"""project work item: a due date and a description

Additive and nullable: a backend that does not read them is unaffected, and
existing to-dos have neither.

Revision ID: c8e2f5a19d47
Revises: e5b1c7d94a26
Create Date: 2026-12-09 22:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c8e2f5a19d47"
down_revision: str | Sequence[str] | None = "e5b1c7d94a26"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("project_work_item", sa.Column("due_date", sa.Date(), nullable=True))
    op.add_column("project_work_item", sa.Column("description", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("project_work_item", "description")
    op.drop_column("project_work_item", "due_date")
