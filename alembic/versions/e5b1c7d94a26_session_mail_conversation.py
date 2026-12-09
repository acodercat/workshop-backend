"""session mail conversation: whether a session was started on the mail page

Additive, defaulting to false: a backend that does not read
``session.mail_conversation`` is unaffected. Sessions started on the mail page
before it are not marked.

Revision ID: e5b1c7d94a26
Revises: 48728c0b2995
Create Date: 2026-12-09 17:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b1c7d94a26"
down_revision: str | Sequence[str] | None = "48728c0b2995"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "session",
        sa.Column("mail_conversation", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("session", "mail_conversation")
