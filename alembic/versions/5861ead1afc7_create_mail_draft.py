"""create mail_draft

What users did with the emails their agent drafted: sent, or saved to the
mailbox's drafts — one row per draft, so none goes out twice. A new table
and two new enum types; the provider reuses ``mail_provider``. Nothing that
exists changes.

Revision ID: 5861ead1afc7
Revises: ba900b492b95
Create Date: 2026-12-05 17:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "5861ead1afc7"
down_revision: str | Sequence[str] | None = "ba900b492b95"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mail_draft",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("tool_use_id", sa.String(length=255), nullable=False),
        sa.Column(
            "provider",
            postgresql.ENUM("GMAIL", "OUTLOOK", name="mail_provider", create_type=False),
            nullable=False,
        ),
        sa.Column("action", sa.Enum("SEND", "SAVE", name="mail_draft_action"), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "DONE", name="mail_draft_status"), nullable=False),
        sa.Column("to", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("cc", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("edited", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("reported_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["session_id"], ["session.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "session_id", "tool_use_id", name="uq_mail_draft_session_id_tool_use_id"
        ),
    )


def downgrade() -> None:
    op.drop_table("mail_draft")
    sa.Enum(name="mail_draft_status").drop(op.get_bind())
    sa.Enum(name="mail_draft_action").drop(op.get_bind())
