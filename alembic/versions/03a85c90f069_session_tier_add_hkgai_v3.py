"""session_tier: add HKGAI_V3

HKGAI V3 is offered beside the capability ladder, so a session or schedule
created on it carries its own tier value. The schedule's ``tier`` column
shares the ``session_tier`` type, so one label serves both.

Added in an autocommit block, as ``c4f8a1d3e9b2`` explains: Postgres refuses
to use a label added in a still-open transaction. Postgres has no
``ALTER TYPE ... DROP VALUE``, so this is one-way.

Revision ID: 03a85c90f069
Revises: e09400a96810
Create Date: 2026-12-07

"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "03a85c90f069"
down_revision: Union[str, Sequence[str], None] = "e09400a96810"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE session_tier ADD VALUE IF NOT EXISTS 'HKGAI_V3'")


def downgrade() -> None:
    raise NotImplementedError(
        "session_tier cannot drop HKGAI_V3: Postgres has no ALTER TYPE ... DROP VALUE."
    )
