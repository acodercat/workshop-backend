"""mail account: whether its grant was refused as gone

The mail page shows a mailbox whose grant the provider refused — revoked
there, or lapsed — as needing to be connected again, instead of the user
learning it from a send that fails. Existing mailboxes start as working.

Revision ID: 7c4a9e2d5b18
Revises: 5b2e8c4f1d73
Create Date: 2026-12-06 16:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c4a9e2d5b18"
down_revision: str | Sequence[str] | None = "5b2e8c4f1d73"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "mail_account",
        sa.Column("access_lost", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("mail_account", "access_lost")
