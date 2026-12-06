"""A mailbox a user has let their agent read.

One row per provider per user, made when the user finishes granting access
at the provider. The tokens are not here: the authorizer
(:mod:`app.integrations.mail`) keeps them, and ``external_account_id`` is
its name for this grant. ``external_user_id`` is the name the user was
granted under there; the worker passes both back when it reads mail.

Neither id is a secret — on its own it reads nothing without the
deployment's own API key — so neither is encrypted.

``access_lost`` is the provider's verdict that the grant no longer
works — revoked there, or lapsed — recorded by whoever met it, a send here
or a read in the worker. Only connecting again clears it.

Deleting the user deletes the row; disconnecting revokes the grant first.
"""

from datetime import datetime

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.integrations.mail.protocol import MailProvider


class MailAccount(Base):
    __tablename__ = "mail_account"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    provider: Mapped[MailProvider] = mapped_column(
        SAEnum(MailProvider, name="mail_provider"), nullable=False
    )
    external_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    external_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # The mailbox's address as the provider reported it, for the page. NULL
    # when it did not say.
    address: Mapped[str | None] = mapped_column(String(320), nullable=True)
    # The grant was refused as gone, so the page asks the user to connect
    # again. Written fenced on ``external_account_id``: a verdict about a
    # grant the user has since replaced must not land on the new one.
    access_lost: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        # A grant is one user's: two rows naming it would let one user's
        # session read another's mail.
        UniqueConstraint("external_account_id", name="uq_mail_account_external_account_id"),
        # One mailbox per provider per user: the page shows a provider as
        # connected or not, and a reconnect replaces the row.
        UniqueConstraint("user_id", "provider", name="uq_mail_account_user_id_provider"),
    )

    def __repr__(self) -> str:
        return f"<MailAccount(id={self.id}, provider={self.provider}, user_id={self.user_id})>"
