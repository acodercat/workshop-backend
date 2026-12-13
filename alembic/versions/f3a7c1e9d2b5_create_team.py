"""teams: team, team_member, user.can_create_teams

A team is a group of people sharing a library and skills; ``team_member``
says who is in it, and as what. ``user.can_create_teams`` is the operator's
switch for who may start one, off for everyone.

**Additive.** A backend or worker that predates it reads none of it, so it
can run ahead of the code. Not the other way round: the new ``User`` model
selects ``can_create_teams``, so run it before deploying the code.

Revision ID: f3a7c1e9d2b5
Revises: e5b9c2d4f781
Create Date: 2026-12-13 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f3a7c1e9d2b5"
down_revision: str | Sequence[str] | None = "e5b9c2d4f781"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ROLE = postgresql.ENUM("MEMBER", "ADMIN", "OWNER", name="team_role", create_type=False)


def upgrade() -> None:
    _ROLE.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "team",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_team_created_by", "team", ["created_by"])

    op.create_table(
        "team_member",
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("role", _ROLE, nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["team_id"], ["team.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("team_id", "user_id"),
    )
    op.create_index("ix_team_member_user_id", "team_member", ["user_id"])

    op.add_column(
        "user",
        sa.Column(
            "can_create_teams", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )


def downgrade() -> None:
    op.drop_column("user", "can_create_teams")
    op.drop_index("ix_team_member_user_id", table_name="team_member")
    op.drop_table("team_member")
    op.drop_index("ix_team_created_by", table_name="team")
    op.drop_table("team")
    _ROLE.drop(op.get_bind(), checkfirst=True)
