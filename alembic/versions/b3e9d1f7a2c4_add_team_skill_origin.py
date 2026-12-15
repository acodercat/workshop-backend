"""add TEAM to skill_origin

A team's skills are ``skill`` rows of origin ``TEAM`` (the next revision).
Its own revision, committed in an autocommit block, because Postgres refuses
to use an enum value added in the still-open transaction, and the next
revision's CHECK constraint names it.

Downgrade is a no-op: Postgres has no ``DROP VALUE``; an unused label is
harmless.

Revision ID: b3e9d1f7a2c4
Revises: a8d4e6f2c913
Create Date: 2026-12-13 20:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "b3e9d1f7a2c4"
down_revision: str | Sequence[str] | None = "a8d4e6f2c913"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE skill_origin ADD VALUE IF NOT EXISTS 'TEAM'")


def downgrade() -> None:
    pass
