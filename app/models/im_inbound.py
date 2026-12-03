"""The messages an account has already taken, so a redelivered one is
dropped.

Platforms redeliver: after a reconnect, when an acknowledgement is lost,
when a poll is repeated from an old cursor. A row is inserted in the
transaction that acts on the message, and ``uq_im_inbound_account_message``
is the whole mechanism — the second arrival fails the insert and nothing
else happens.

Rows are only ever compared against new arrivals, so old ones are swept
(:mod:`app.services.im.inbox`).
"""

from datetime import datetime

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class ImInbound(Base):
    __tablename__ = "im_inbound"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("im_account.id", ondelete="CASCADE"), nullable=False
    )
    # The platform's id for the message.
    external_message_id: Mapped[str] = mapped_column(String(255), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("account_id", "external_message_id", name="uq_im_inbound_account_message"),
        # The sweep deletes by age.
        Index("ix_im_inbound_received_at", "received_at"),
    )
