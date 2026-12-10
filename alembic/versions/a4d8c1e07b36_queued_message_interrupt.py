"""queued message: interrupt the running turn with this one

Additive, default false: a backend that does not read it leaves every row
waiting as before, and existing rows are not armed.

Revision ID: a4d8c1e07b36
Revises: c8e2f5a19d47
Create Date: 2026-12-10 17:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d8c1e07b36"
down_revision: str | Sequence[str] | None = "c8e2f5a19d47"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "queued_message",
        sa.Column("interrupt", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("queued_message", "interrupt")
