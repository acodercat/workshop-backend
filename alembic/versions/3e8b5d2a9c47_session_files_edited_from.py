"""Record which deliverable an edited copy was made from."""

import sqlalchemy as sa
from alembic import op

revision = "3e8b5d2a9c47"
down_revision = "c41ab3970d8e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("session_files", sa.Column("edited_from", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("session_files", "edited_from")
