"""Schemas for the /api/mail-accounts surface: the mailboxes a user lets
their agent read.

No response carries the authorizer's ids for the grant or its owner — the
page has no use for them.
"""

from datetime import datetime

from pydantic import BaseModel

from app.integrations.mail.protocol import MailProvider
from app.models.mail_account import MailAccount


class MailAccountResponse(BaseModel):
    """One connected mailbox. ``address`` is what the provider reported,
    and absent when it reported nothing."""

    id: int
    provider: MailProvider
    address: str | None
    created_at: datetime

    @classmethod
    def of(cls, account: MailAccount) -> "MailAccountResponse":
        return cls(
            id=account.id,
            provider=account.provider,
            address=account.address,
            created_at=account.created_at,
        )


class MailProviderResponse(BaseModel):
    """One provider the user can connect a mailbox on, as ``GET
    /api/mail-accounts`` lists it, with the user's mailbox there."""

    provider: MailProvider
    account: MailAccountResponse | None

    @classmethod
    def of(cls, provider: MailProvider, account: MailAccount | None) -> "MailProviderResponse":
        return cls(provider=provider, account=MailAccountResponse.of(account) if account else None)


class MailAuthorizationCreate(BaseModel):
    """Body of ``POST /api/mail-accounts/authorizations``."""

    provider: MailProvider


class MailAuthorizationResponse(BaseModel):
    """Where to send the user to grant access."""

    authorization_url: str


class MailAccountCreate(BaseModel):
    """Body of ``POST /api/mail-accounts``: record the grant the user just
    made on ``provider``."""

    provider: MailProvider
