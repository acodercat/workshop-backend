"""A chat account a user has connected, to reach their agent from.

One row per account on a platform — a WeChat bot or a WeCom bot the user
scanned in, or the user's own WhatsApp account, linked as a device of it. The row holds what the platform's adapter needs to open the
account's channel (``encrypted_credential``, and ``receive_cursor`` for a
platform that is polled) and who the account answers to.

**It answers one person.** ``owner_external_id`` is the platform's id for
the user who connected the account, and a message from anyone else is
ignored: the agent acts with the user's files, skills and credits, so
whoever can message it can spend them. A platform whose connecting step
does not say who the owner is leaves the column NULL; the account then
answers nobody until its owner claims it from inside the chat
(:mod:`app.services.im.accounts`).

Deleting the user deletes the row, and with it the credential.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.integrations.im.protocol import Platform


class ImAccountStatus(StrEnum):
    """Whether the gateway should hold the account's channel open.

    - ``ACTIVE`` — yes.
    - ``REAUTH_REQUIRED`` — no: the platform refused the credential, and
      only the user connecting the account again can replace it.
    """

    ACTIVE = "ACTIVE"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"


class ImChannelFault(StrEnum):
    """Why an account's channel last went down, for the account's page.

    - ``UNAVAILABLE`` — the platform could not be reached; retrying.
    - ``SUPERSEDED`` — another connection took the account's place;
      retrying after a while.
    - ``AUTH_EXPIRED`` — the platform refused the credential.
    - ``CREDENTIAL_UNREADABLE`` — the stored credential would not open.

    The last two come with ``REAUTH_REQUIRED``. Stored as plain VARCHAR
    (``native_enum=False``), like ``session_turn.termination_reason``: a
    descriptive field, read by no query.
    """

    UNAVAILABLE = "unavailable"
    SUPERSEDED = "superseded"
    AUTH_EXPIRED = "auth_expired"
    CREDENTIAL_UNREADABLE = "credential_unreadable"


class ImAccount(Base):
    __tablename__ = "im_account"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[Platform] = mapped_column(SAEnum(Platform, name="im_platform"), nullable=False)
    # The platform's id for the account.
    external_account_id: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Fernet ciphertext of the adapter's credential, as JSON
    # (``app.services.im.credentials``). Under its own key.
    encrypted_credential: Mapped[str] = mapped_column(Text, nullable=False)
    # Where a polled platform's feed was read up to; the adapter's own
    # token. NULL for a platform that pushes, and before the first poll.
    receive_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[ImAccountStatus] = mapped_column(
        SAEnum(ImAccountStatus, name="im_account_status"),
        nullable=False,
        default=ImAccountStatus.ACTIVE,
        server_default=ImAccountStatus.ACTIVE.value,
    )
    # Why the channel last went down. Cleared each time the gateway opens
    # it again.
    channel_fault: Mapped[ImChannelFault | None] = mapped_column(
        SAEnum(
            ImChannelFault,
            native_enum=False,
            create_constraint=False,
            length=32,
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # One row per platform account, whoever connects it: a second user
        # scanning the same bot must not end up sharing its feed.
        UniqueConstraint("platform", "external_account_id", name="uq_im_account_platform_account"),
        # One account per platform per user: the page shows a platform as
        # connected or not.
        UniqueConstraint("user_id", "platform", name="uq_im_account_user_id_platform"),
    )

    def __repr__(self) -> str:
        return f"<ImAccount(id={self.id}, platform={self.platform}, user_id={self.user_id})>"
