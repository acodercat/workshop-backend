"""create mail_account

The mailboxes users let their agent read (``mail_account``), the sessions
that have each on (``session_mail_account``), and the per-turn snapshot of
them (``session_turn.mail_accounts``). New tables and a column with a
default, so code that predates them keeps running against this schema.

Revision ID: ba900b492b95
Revises: bcbb629e1968
Create Date: 2026-12-05 14:29:38.985937

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "ba900b492b95"
down_revision: str | Sequence[str] | None = "bcbb629e1968"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "mail_account",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.Enum("GMAIL", "OUTLOOK", name="mail_provider"), nullable=False),
        sa.Column("external_account_id", sa.String(length=255), nullable=False),
        sa.Column("external_user_id", sa.String(length=255), nullable=False),
        sa.Column("address", sa.String(length=320), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("external_account_id", name="uq_mail_account_external_account_id"),
        sa.UniqueConstraint("user_id", "provider", name="uq_mail_account_user_id_provider"),
    )
    op.create_table(
        "session_mail_account",
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("mail_account_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["mail_account_id"], ["mail_account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["session.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id", "mail_account_id"),
    )
    op.create_index(
        "ix_session_mail_account_mail_account_id",
        "session_mail_account",
        ["mail_account_id"],
    )
    op.add_column(
        "session_turn",
        sa.Column(
            "mail_accounts",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("session_turn", "mail_accounts")
    op.drop_index("ix_session_mail_account_mail_account_id", table_name="session_mail_account")
    op.drop_table("session_mail_account")
    op.drop_table("mail_account")
    sa.Enum(name="mail_provider").drop(op.get_bind())
