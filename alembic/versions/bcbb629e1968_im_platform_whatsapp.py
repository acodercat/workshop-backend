"""im_platform: add WHATSAPP

A third chat platform a user can connect an account on. Only the enum's
value: rows of it appear once a deployment offers the platform, and code
that predates it never meets one — the gateway holds only the platforms it
has an adapter for.

Revision ID: bcbb629e1968
Revises: ec7e789ba8dc
Create Date: 2026-12-04

"""

from typing import Sequence, Union

from alembic import op

revision: str = "bcbb629e1968"
down_revision: Union[str, Sequence[str], None] = "ec7e789ba8dc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Committed on its own, as ``c7a2f4e9b108`` does: Postgres refuses to
    # use a value added in a transaction still open, and a later revision
    # of the same run may name it.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE im_platform ADD VALUE IF NOT EXISTS 'WHATSAPP'")


def downgrade() -> None:
    # Postgres cannot drop a value from an enum; left in place, it is unused.
    pass
