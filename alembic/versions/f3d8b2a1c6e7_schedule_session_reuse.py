"""Store a schedule's conversation mode and the turn of each occurrence.

Revision ID: f3d8b2a1c6e7
Revises: a7c3e1b9d4f2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3d8b2a1c6e7"
down_revision: str | Sequence[str] | None = "a7c3e1b9d4f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "schedule",
        sa.Column("session_mode", sa.String(16), server_default="NEW_EACH_RUN", nullable=False),
    )
    op.create_check_constraint(
        "ck_schedule_session_mode", "schedule", "session_mode IN ('NEW_EACH_RUN', 'REUSE')"
    )
    op.add_column("schedule", sa.Column("reuse_session_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_schedule_reuse_session_id",
        "schedule",
        "session",
        ["reuse_session_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_schedule_reuse_session_id", "schedule", ["reuse_session_id"])

    op.add_column("schedule_run", sa.Column("turn_id", sa.BigInteger(), nullable=True))
    # Before reuse, the scheduled turn was always the first one in its session.
    op.execute(
        """
        UPDATE schedule_run AS run
        SET turn_id = (
            SELECT turn.id FROM session_turn AS turn
            WHERE turn.session_id = run.session_id
            ORDER BY turn.id
            LIMIT 1
        )
        WHERE run.session_id IS NOT NULL
        """
    )
    op.create_foreign_key(
        "fk_schedule_run_turn_id",
        "schedule_run",
        "session_turn",
        ["turn_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_schedule_run_turn_id", "schedule_run", ["turn_id"])


def downgrade() -> None:
    op.drop_index("ix_schedule_run_turn_id", table_name="schedule_run")
    op.drop_constraint("fk_schedule_run_turn_id", "schedule_run", type_="foreignkey")
    op.drop_column("schedule_run", "turn_id")
    op.drop_index("ix_schedule_reuse_session_id", table_name="schedule")
    op.drop_constraint("fk_schedule_reuse_session_id", "schedule", type_="foreignkey")
    op.drop_column("schedule", "reuse_session_id")
    op.drop_constraint("ck_schedule_session_mode", "schedule", type_="check")
    op.drop_column("schedule", "session_mode")
