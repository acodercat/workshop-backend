"""email draft: the attachments that went with it

An email the agent drafts can now carry files, and the user can drop any of
them before sending. The outcome keeps which went out, by file key, so the
card shows the message as it left. Drafts handled before this had none.

Revision ID: 5b2e8c4f1d73
Revises: 3d8f1b6e2a90
Create Date: 2026-12-06 14:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "5b2e8c4f1d73"
down_revision: str | Sequence[str] | None = "3d8f1b6e2a90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "email_draft_outcome",
        sa.Column(
            "attachments",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("email_draft_outcome", "attachments")
