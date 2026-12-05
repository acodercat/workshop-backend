"""The contract between the application and whatever holds mailbox access.

A user grants access to a mailbox out of band — at the provider's consent
page — and the application only ever sees the result: a *grant*, named by
the authorizer's own id, that it can read back and revoke. The tokens stay
with the authorizer, so swapping Composio for an OAuth app of our own
replaces the implementation of :class:`MailAuthorizer` and nothing else.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class MailProvider(StrEnum):
    """The mailboxes a user can connect. Values are the Postgres
    ``mail_provider`` enum's."""

    GMAIL = "GMAIL"
    OUTLOOK = "OUTLOOK"


class MailAuthorizerError(Exception):
    """The authorizer could not be reached, or refused the request. Not the
    user's doing."""


@dataclass(frozen=True)
class PendingGrant:
    """A grant the user has been sent to make: its id, to read it back once
    the user returns, and the page they make it on."""

    grant_id: str
    authorization_url: str


@dataclass(frozen=True)
class MailGrant:
    """A grant as the authorizer reports it.

    ``active`` is whether the provider issued tokens at all. ``can_read_mail``
    is whether they cover the mailbox: a provider's consent page can let the
    user untick the mail permission and still finish, which leaves a grant
    that is active and useless.
    """

    # The authorizer's id for the user the grant was made for.
    owner_id: str
    active: bool
    can_read_mail: bool
    # The mailbox's address, as the provider reports it.
    address: str | None


class MailAuthorizer(Protocol):
    """Grants mailbox access and keeps the tokens.

    Every method but :meth:`offers` may raise :class:`MailAuthorizerError`.
    """

    def offers(self, provider: MailProvider) -> bool:
        """Whether a user can connect this provider here."""
        ...

    async def begin(self, owner_id: str, provider: MailProvider, return_url: str) -> PendingGrant:
        """Start a grant for ``owner_id``; the user comes back to
        ``return_url`` when they are done at the provider."""
        ...

    async def read(self, grant_id: str) -> MailGrant:
        """The grant as it stands now."""
        ...

    async def revoke(self, grant_id: str) -> None:
        """Withdraw the grant and forget its tokens. Idempotent."""
        ...
