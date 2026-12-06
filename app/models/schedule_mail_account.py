"""Which mailboxes a scheduled task's sessions let their agent read.

The mailbox counterpart of :mod:`app.models.schedule_mcp_server`, for the
same reasons: a table, so ``ON DELETE CASCADE`` takes a disconnected mailbox
out of every schedule that had it on; and separate from
``session_mail_account``, since a schedule's set is edited in a form and only
read when it fires.

Read once per firing, in :func:`app.workers.schedule_dispatcher._enqueue`,
and handed to ``build_session``, which switches them on in the new session.
From there the ordinary path takes over: the enqueue resolves them against
the live ``mail_account`` rows into ``session_turn.mail_accounts``.
"""

from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, Index, Integer
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class ScheduleMailAccount(Base):
    __tablename__ = "schedule_mail_account"

    schedule_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("schedule.id", ondelete="CASCADE"), primary_key=True
    )
    mail_account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("mail_account.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # The composite key leads with ``schedule_id``, so it cannot serve the
        # cascade from ``mail_account``; Postgres does not index FK columns.
        Index("ix_schedule_mail_account_mail_account_id", "mail_account_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<ScheduleMailAccount(schedule_id={self.schedule_id}, "
            f"mail_account_id={self.mail_account_id})>"
        )
