"""meeting_trash_favorite: a favorite to put back on restore

Trashing a favorited meeting takes the favorite off, so it leaves the
favorites list, and keeps one row per user and meeting to put it back when
the meeting leaves the bin. Meetings are Meeting's, named by their remote
ids. The row existing is the whole record.

A new table only: nothing existing reads or writes it, so the revision and
the backend that uses it deploy in either order.

Revision ID: 48728c0b2995
Revises: d8a3f6c2b915
Create Date: 2026-12-09 17:01:05.214390

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "48728c0b2995"
down_revision: Union[str, Sequence[str], None] = "d8a3f6c2b915"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "meeting_trash_favorite",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("meeting_id", sa.String(length=520), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "meeting_id"),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("meeting_trash_favorite")
