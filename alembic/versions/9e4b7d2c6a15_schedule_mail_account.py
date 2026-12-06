"""schedule mail account: the mailboxes a scheduled task reads

A scheduled task can have mailboxes on, as a session can: each firing
switches them on in the session it opens. A new table, so code that
predates it keeps running against this schema.

Revision ID: 9e4b7d2c6a15
Revises: 7c4a9e2d5b18
Create Date: 2026-12-06 17:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9e4b7d2c6a15"
down_revision: str | Sequence[str] | None = "7c4a9e2d5b18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "schedule_mail_account",
        sa.Column("schedule_id", sa.Integer(), nullable=False),
        sa.Column("mail_account_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["mail_account_id"], ["mail_account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["schedule_id"], ["schedule.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("schedule_id", "mail_account_id"),
    )
    op.create_index(
        "ix_schedule_mail_account_mail_account_id",
        "schedule_mail_account",
        ["mail_account_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_schedule_mail_account_mail_account_id", table_name="schedule_mail_account")
    op.drop_table("schedule_mail_account")
