"""meeting_minutes_backup: the minutes a save replaced

Each save of a meeting's minutes keeps those it replaced, in all three
languages, one row per user and meeting, so they can be restored. Meetings
are Meeting's, named by their remote ids.

A new table only: nothing existing reads or writes it, so the revision and
the backend that uses it deploy in either order.

Revision ID: 2be1a7c21a96
Revises: cfa95eddeee2
Create Date: 2026-12-07 20:50:36.553089

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "2be1a7c21a96"
down_revision: Union[str, Sequence[str], None] = "cfa95eddeee2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "meeting_minutes_backup",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("meeting_id", sa.String(length=520), nullable=False),
        sa.Column("tc", sa.Text(), nullable=False),
        sa.Column("sc", sa.Text(), nullable=False),
        sa.Column("en", sa.Text(), nullable=False),
        sa.Column(
            "replaced_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "meeting_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("meeting_minutes_backup")
