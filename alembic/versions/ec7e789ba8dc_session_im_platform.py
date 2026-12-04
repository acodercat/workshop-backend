"""session: im_platform — the chat platform a session was opened from

NULL for a session opened on the page. Sessions chats opened before this
revision are backfilled from the chat that still points at them; one whose
chat has since moved on or been disconnected has nothing left to say where
it came from, and stays NULL.

Revision ID: ec7e789ba8dc
Revises: c059f96acc1e
Create Date: 2026-12-04

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "ec7e789ba8dc"
down_revision: Union[str, Sequence[str], None] = "c059f96acc1e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "session",
        sa.Column(
            "im_platform",
            postgresql.ENUM("WEIXIN", "WECOM", name="im_platform", create_type=False),
            nullable=True,
        ),
    )
    op.execute(
        """
        UPDATE session
        SET im_platform = im_account.platform
        FROM im_conversation
        JOIN im_account ON im_account.id = im_conversation.account_id
        WHERE im_conversation.session_id = session.id
        """
    )


def downgrade() -> None:
    op.drop_column("session", "im_platform")
