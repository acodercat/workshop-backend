"""Which mailboxes a session lets its agent read.

The mailbox counterpart of ``session_mcp_server``, for the same reasons: a
switch in the composer that applies to every turn of the session from then
on, kept as a table so ``ON DELETE CASCADE`` takes a disconnected mailbox
out of every session that had it on. Each enqueue resolves it into
``session_turn.mail_accounts``, the record of what one turn actually got.
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, Index, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class SessionMailAccount(Base):
    __tablename__ = "session_mail_account"

    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("session.id", ondelete="CASCADE"), primary_key=True
    )
    mail_account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("mail_account.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # The composite key leads with ``session_id``, so it cannot serve the
        # cascade from ``mail_account``; Postgres does not index FK columns.
        Index("ix_session_mail_account_mail_account_id", "mail_account_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<SessionMailAccount(session_id={self.session_id}, "
            f"mail_account_id={self.mail_account_id})>"
        )
