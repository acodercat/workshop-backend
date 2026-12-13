"""team invitations: links that add whoever opens them to a team

``team_invitation`` holds the hash of each link's token, the role it adds
with, how many joined through it, and when it was revoked.

**Additive.** A new table on the existing ``team_role`` type; code that
predates it never reads it. Run it before deploying the code that does.

Revision ID: d4b8f2a6c7e1
Revises: c7a2e5f9b3d1
Create Date: 2026-12-13 23:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d4b8f2a6c7e1"
down_revision: str | Sequence[str] | None = "c7a2e5f9b3d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROLE = postgresql.ENUM(name="team_role", create_type=False)


def upgrade() -> None:
    op.create_table(
        "team_invitation",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("role", _ROLE, nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("use_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("revoked_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["team_id"], ["team.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index("ix_team_invitation_team_id", "team_invitation", ["team_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_team_invitation_team_id", table_name="team_invitation")
    op.drop_table("team_invitation")
