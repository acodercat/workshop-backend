"""meetings: index the live recordings the archiver sweeps

The archiver closes live recordings gone quiet every few seconds; without
this its query reads the whole table. Partial, like the archiving queue's,
so it holds only recordings being made. The table is small, so it is built
in the ordinary transaction.

Revision ID: 3b3482677d9b
Revises: 63f437579997
Create Date: 2026-12-03

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "3b3482677d9b"
down_revision: Union[str, Sequence[str], None] = "63f437579997"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_meeting_recording_live",
        "meeting_recording",
        ["updated_at"],
        postgresql_where=sa.text("status = 'RECORDING'"),
    )


def downgrade() -> None:
    op.drop_index("ix_meeting_recording_live", table_name="meeting_recording")
