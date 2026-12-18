"""Separate team archives from deletion and allow longer names."""

import sqlalchemy as sa
from alembic import op

revision = "71ad04bc93ef"
down_revision = "a7c3e1b9d4f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("team", "name", existing_type=sa.String(100), type_=sa.String(255))
    op.add_column("team", sa.Column("archived_at", sa.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    # The old schema would make every archived team accessible again.
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM team WHERE archived_at IS NOT NULL)")
    ):
        raise RuntimeError("Cannot downgrade while teams are archived.")
    op.alter_column("team", "name", existing_type=sa.String(255), type_=sa.String(100))
    op.drop_column("team", "archived_at")
