"""meeting live summaries

A live recording keeps a running summary while the meeting runs, every
version of it (``meeting_live_summary``). Each version takes in the caption
lines no earlier one has; which one took a line in is marked on the line
(``meeting_recording_line.summarized_in``), since lines arrive out of order
and their ``seq`` has gaps.

**Downgrade** drops the summaries and the marks.

Revision ID: 05b4b77053aa
Revises: a73ebb235d0c
Create Date: 2026-11-30

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "05b4b77053aa"
down_revision: Union[str, Sequence[str], None] = "a73ebb235d0c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "meeting_live_summary",
        sa.Column("recording_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["recording_id"], ["meeting_recording.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("recording_id", "version"),
    )
    op.add_column("meeting_recording_line", sa.Column("summarized_in", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("meeting_recording_line", "summarized_in")
    op.drop_table("meeting_live_summary")
