"""meeting_term: the words recognition gets wrong, and how it hears them

Each row is a user's term: a correct spelling, once per user, and the
variants recognition hears instead. Live captions and a finished meeting's
transcript are corrected by the enabled ones.

A new table only: nothing existing reads or writes it, so the revision and
the backend that uses it deploy in either order.

Revision ID: 6e1d4b9a2c07
Revises: 2be1a7c21a96
Create Date: 2026-12-08 10:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "6e1d4b9a2c07"
down_revision: str | Sequence[str] | None = "2be1a7c21a96"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "meeting_term",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("text", sa.String(length=64), nullable=False),
        sa.Column(
            "variants",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="[]",
            nullable=False,
        ),
        sa.Column("enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "text", name="uq_meeting_term_user_text"),
    )


def downgrade() -> None:
    op.drop_table("meeting_term")
