"""meeting topic analysis

A user's analysis of a hosted meeting's topics (``meeting_topic_analysis``): what
it discussed matter by matter, each point citing transcript lines. Written
by this deployment's model, so kept here — one per user and meeting,
replaced when it is redone. The meeting itself is Meeting's and is named by
its remote id.

**Downgrade** drops the analyses.

Revision ID: a85f631838a1
Revises: 05b4b77053aa
Create Date: 2026-11-30

"""

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "a85f631838a1"
down_revision: Union[str, Sequence[str], None] = "05b4b77053aa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "meeting_topic_analysis",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("meeting_id", sa.String(length=520), nullable=False),
        sa.Column("language", sa.String(length=2), nullable=False),
        sa.Column("topics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "meeting_id"),
    )


def downgrade() -> None:
    op.drop_table("meeting_topic_analysis")
