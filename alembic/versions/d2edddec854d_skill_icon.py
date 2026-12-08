"""skill: the icon the client draws for it, by name

``skill.icon`` — a name from the client's icon catalog, as
``project.icon``. Read from a bundle's ``SKILL.md`` ``metadata.icon`` and
editable on the console; NULL draws the client's default.

Additive and nullable, so existing skills behave exactly as before and the
revision and the backend using it deploy in either order. Plain DDL: a
nullable column without a default does not rewrite the table.

Revision ID: d2edddec854d
Revises: 1a8f460beee1
Create Date: 2026-12-08 18:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2edddec854d"
down_revision: str | Sequence[str] | None = "1a8f460beee1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("skill", sa.Column("icon", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("skill", "icon")
