"""team creation switch: only accounts an operator lets in may start teams

``user.can_create_teams``, off for every account until an operator turns it
on (``scripts/manage_team_creation.py``). Being added to a team needs
nothing; teams already started stay.

**Additive.** A column with a server default; code that predates it never
reads it. Run it before deploying the code that does.

Revision ID: e2c6a9f4b8d3
Revises: d4b8f2a6c7e1
Create Date: 2026-12-13 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2c6a9f4b8d3"
down_revision: str | Sequence[str] | None = "d4b8f2a6c7e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column(
            "can_create_teams", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )


def downgrade() -> None:
    op.drop_column("user", "can_create_teams")
