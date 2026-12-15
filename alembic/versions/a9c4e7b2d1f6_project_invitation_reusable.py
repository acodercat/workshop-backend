"""project invitations: one link for many people, as a team's

``project_invitation.use_count`` replaces ``accepted_by`` / ``accepted_at``:
a link is usable by everyone who opens it until it expires or is revoked.
A link already used was spent under the old rule, and whoever sent it
believes it so; it is revoked as it was accepted, so it does not come back
to life, and counts its one use.

**Not additive.** The code before it reads the dropped columns; the deploy
stops it before migrating. Going down cannot tell who used a link, so every
link used is left revoked rather than reopened.

Revision ID: a9c4e7b2d1f6
Revises: e2c6a9f4b8d3
Create Date: 2026-12-14 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a9c4e7b2d1f6"
down_revision: str | Sequence[str] | None = "e2c6a9f4b8d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project_invitation",
        sa.Column("use_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.execute(
        "UPDATE project_invitation"
        " SET use_count = 1, revoked_at = COALESCE(revoked_at, accepted_at)"
        " WHERE accepted_at IS NOT NULL"
    )
    op.drop_column("project_invitation", "accepted_at")
    op.drop_column("project_invitation", "accepted_by")


def downgrade() -> None:
    op.add_column(
        "project_invitation",
        sa.Column(
            "accepted_by",
            sa.Integer(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "project_invitation",
        sa.Column("accepted_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE project_invitation SET revoked_at = now()"
        " WHERE use_count > 0 AND revoked_at IS NULL"
    )
    op.drop_column("project_invitation", "use_count")
