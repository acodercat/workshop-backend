"""A chat on a connected account, and the session it talks to.

The first message of a chat opens a session; later ones continue it, until
the user asks for a new one. The row is that pointer, plus the two things
needed to answer in the chat:

- ``reply_context`` — the token the platform gave with the chat's latest
  message and wants back with a reply (see
  :mod:`app.integrations.im.protocol`).
- ``delivered_turn_id`` — the outbox cursor: every turn of the session up
  to this one has been answered in the chat, or was there before the chat
  took the session up. The outbox sends what ended after it, in order
  (:mod:`app.services.im.outbox`).
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class ImConversation(Base):
    __tablename__ = "im_conversation"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("im_account.id", ondelete="CASCADE"), nullable=False
    )
    # The platform's id for the chat.
    external_chat_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # Deleting the session ends the conversation: the chat's next message
    # opens a new one.
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("session.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reply_context: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Not a foreign key: a cursor is compared, never followed, and it must
    # survive the turn it names.
    delivered_turn_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("account_id", "external_chat_id", name="uq_im_conversation_account_chat"),
    )

    def __repr__(self) -> str:
        return f"<ImConversation(id={self.id}, session_id={self.session_id})>"
