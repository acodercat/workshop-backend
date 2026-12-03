"""im: im_account, im_conversation, im_inbound

The chat accounts users connect to reach their agent from, the chats on
them, and the record that makes an arriving message act once; see
``app/models/im_account.py``, ``im_conversation.py`` and ``im_inbound.py``.
Three new, empty tables, built in the ordinary transaction.

Revision ID: c059f96acc1e
Revises: 3b3482677d9b
Create Date: 2026-12-03

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c059f96acc1e"
down_revision: Union[str, Sequence[str], None] = "3b3482677d9b"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "im_account",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("platform", sa.Enum("WEIXIN", "WECOM", name="im_platform"), nullable=False),
        sa.Column("external_account_id", sa.String(length=255), nullable=False),
        sa.Column("owner_external_id", sa.String(length=255), nullable=True),
        sa.Column("encrypted_credential", sa.Text(), nullable=False),
        sa.Column("receive_cursor", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.Enum("ACTIVE", "REAUTH_REQUIRED", name="im_account_status"),
            server_default="ACTIVE",
            nullable=False,
        ),
        sa.Column("channel_fault", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "platform", "external_account_id", name="uq_im_account_platform_account"
        ),
        sa.UniqueConstraint("user_id", "platform", name="uq_im_account_user_id_platform"),
    )
    op.create_table(
        "im_conversation",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("external_chat_id", sa.String(length=255), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("reply_context", sa.Text(), nullable=True),
        sa.Column("delivered_turn_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["im_account.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["session_id"], ["session.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "external_chat_id", name="uq_im_conversation_account_chat"
        ),
    )
    op.create_index("ix_im_conversation_session_id", "im_conversation", ["session_id"])
    op.create_table(
        "im_inbound",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("external_message_id", sa.String(length=255), nullable=False),
        sa.Column(
            "received_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["account_id"], ["im_account.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "account_id", "external_message_id", name="uq_im_inbound_account_message"
        ),
    )
    op.create_index("ix_im_inbound_received_at", "im_inbound", ["received_at"])


def downgrade() -> None:
    op.drop_index("ix_im_inbound_received_at", table_name="im_inbound")
    op.drop_table("im_inbound")
    op.drop_index("ix_im_conversation_session_id", table_name="im_conversation")
    op.drop_table("im_conversation")
    op.drop_table("im_account")
    sa.Enum(name="im_account_status").drop(op.get_bind())
    sa.Enum(name="im_platform").drop(op.get_bind())
