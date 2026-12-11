"""queued message: drop interrupt

"Stop and send" is withdrawn and a queued message steers the running turn
again. Nothing reads the flag any more, so a row still marked just waits.

Revision ID: e5b9c2d4f781
Revises: a4d8c1e07b36
Create Date: 2026-12-11 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b9c2d4f781"
down_revision: str | Sequence[str] | None = "a4d8c1e07b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("queued_message", "interrupt")


def downgrade() -> None:
    op.add_column(
        "queued_message",
        sa.Column("interrupt", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
