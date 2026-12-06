"""session_turn: a requested stop, and when usage was last reported

``cancel_reason``: the cancel endpoint records a stop on the running turn as
well as publishing it; the worker reads it back with each lease renewal, so a
stop published while its subscription was reconnecting still arrives.

``interim_reported_at``: when the renewal last wrote the interim usage. A
turn whose worker was lost is billed for that report, and ends at its time,
not at whenever the loss was found.

Both nullable, so code on either side that predates them keeps running.

Revision ID: b3e8f1a6c2d4
Revises: 9e4b7d2c6a15
Create Date: 2026-12-06 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b3e8f1a6c2d4"
down_revision: str | Sequence[str] | None = "9e4b7d2c6a15"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("session_turn", sa.Column("cancel_reason", sa.String(length=32), nullable=True))
    op.add_column(
        "session_turn",
        sa.Column("interim_reported_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("session_turn", "interim_reported_at")
    op.drop_column("session_turn", "cancel_reason")
