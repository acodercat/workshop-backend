"""meeting_matter: meetings linked as being about the same matter

A user links meetings under a name (``meeting_matter``, one name once per
user) and a meeting's page lists the matters it is in
(``meeting_matter_member``, looked up by meeting). Meetings are Meeting's,
named by their remote ids; their titles and times are kept as linked.

New tables only: nothing existing reads or writes them, so the revision and
the backend that uses them deploy in either order.

Revision ID: cfa95eddeee2
Revises: afce539eaedd
Create Date: 2026-12-07 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "cfa95eddeee2"
down_revision: str | Sequence[str] | None = "afce539eaedd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "meeting_matter",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "title", name="uq_meeting_matter_user_title"),
    )
    op.create_table(
        "meeting_matter_member",
        sa.Column("matter_id", sa.Integer(), nullable=False),
        sa.Column("meeting_id", sa.String(length=520), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("time", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "added_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["matter_id"], ["meeting_matter.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("matter_id", "meeting_id"),
    )
    op.create_index("ix_meeting_matter_member_meeting_id", "meeting_matter_member", ["meeting_id"])


def downgrade() -> None:
    op.drop_index("ix_meeting_matter_member_meeting_id", table_name="meeting_matter_member")
    op.drop_table("meeting_matter_member")
    op.drop_table("meeting_matter")
