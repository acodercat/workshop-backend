"""team_member: one owner per team

A team keeps a single owner. Where a team already has several, the earliest
(``created_at``, then ``user_id``) stays the owner and the others become
admins; the links those others made are revoked, as a transfer does.

**Not additive.** The code before this makes a second owner with the update
the index rejects. Stop that code before migrating.

Going down drops the index. It does not restore the extra owners.

Revision ID: b7e4c2a9d1f6
Revises: c3e8a1f5d7b2
Create Date: 2026-12-16 14:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e4c2a9d1f6"
down_revision: str | Sequence[str] | None = "c3e8a1f5d7b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Owners other than the earliest one of each team.
_EXTRA_OWNERS = """
SELECT team_id, user_id
FROM team_member
WHERE role = 'OWNER'
  AND (team_id, user_id) NOT IN (
    SELECT DISTINCT ON (team_id) team_id, user_id
    FROM team_member
    WHERE role = 'OWNER'
    ORDER BY team_id, created_at, user_id
  )
"""


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE team_invitation AS invitation"
            " SET revoked_at = now()"
            " WHERE invitation.revoked_at IS NULL"
            " AND (invitation.team_id, invitation.created_by) IN (" + _EXTRA_OWNERS + ")"
        )
    )
    op.execute(
        sa.text(
            "UPDATE team_member AS member"
            " SET role = 'ADMIN'"
            " WHERE (member.team_id, member.user_id) IN (" + _EXTRA_OWNERS + ")"
        )
    )
    op.create_index(
        "uq_team_member_one_owner",
        "team_member",
        ["team_id"],
        unique=True,
        postgresql_where=sa.text("role = 'OWNER'"),
    )


def downgrade() -> None:
    op.drop_index("uq_team_member_one_owner", table_name="team_member")
