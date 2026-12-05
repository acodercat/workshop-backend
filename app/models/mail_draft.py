"""What the user did with an email the agent drafted.

The agent cannot send mail: its ``email_draft`` tool only proposes one, and
the conversation shows it as a card the user edits and then sends, or saves
to their mailbox's drafts (:mod:`app.services.mail.drafts`). This row is
that click, keyed by the draft's tool call. Its uniqueness is what keeps a
double click, a second tab or a retry from sending the same email twice: the
row is committed as ``PENDING`` before the provider is asked, and only the
request that wrote it goes on to ask.

The row keeps the message as the user approved it — the card shows that once
it is done — and whether it differs from what the agent proposed, which the
agent is told on the user's next message (``reported_at``).

A row left ``PENDING`` belongs to a request that died between the two
commits: the email may or may not have gone out. It is never sent again.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    Enum as SAEnum,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.integrations.mail.protocol import MailProvider


class MailDraftAction(StrEnum):
    """What the user chose to do with a draft."""

    SEND = "SEND"
    # Into the mailbox's own drafts, to finish and send from there.
    SAVE = "SAVE"


class MailDraftStatus(StrEnum):
    # Claimed; the provider has not answered yet.
    PENDING = "PENDING"
    DONE = "DONE"


class MailDraft(Base):
    __tablename__ = "mail_draft"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("session.id", ondelete="CASCADE"), nullable=False
    )
    # The ``email_draft`` call in the session's messages that proposed it.
    tool_use_id: Mapped[str] = mapped_column(String(255), nullable=False)
    provider: Mapped[MailProvider] = mapped_column(
        SAEnum(MailProvider, name="mail_provider"), nullable=False
    )
    action: Mapped[MailDraftAction] = mapped_column(
        SAEnum(MailDraftAction, name="mail_draft_action"), nullable=False
    )
    status: Mapped[MailDraftStatus] = mapped_column(
        SAEnum(MailDraftStatus, name="mail_draft_status"), nullable=False
    )
    # The message as the user approved it.
    to: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    cc: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    # Whether the user changed what the agent proposed before approving it.
    edited: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    completed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # When the agent was told what became of it; NULL until a message the
    # user sends afterwards carries the news.
    reported_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # One click per draft — the guard against sending it twice.
        UniqueConstraint("session_id", "tool_use_id", name="uq_mail_draft_session_id_tool_use_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<MailDraft(id={self.id}, session_id={self.session_id}, "
            f"action={self.action}, status={self.status})>"
        )
