"""The contract between the application and whatever holds mailbox access.

A user grants access to a mailbox out of band — at the provider's consent
page — and the application only ever sees the result: a *grant*, named by
the authorizer's own id, that it can read back and revoke
(:class:`MailAuthorizer`), and send mail through (:class:`MailOutbox`). The
tokens stay with the authorizer, so swapping Composio for an OAuth app of
our own replaces the implementations of these two and nothing else.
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


@dataclass(frozen=True)
class Mailbox:
    """One user's mailbox, as the authorizer names it."""

    provider: MailProvider
    grant_id: str
    # The authorizer's id for the user the grant was made for.
    owner_id: str


@dataclass(frozen=True)
class OutgoingMail:
    """A message the user has approved, as plain text.

    ``in_reply_to`` is the provider's id of the message this answers, or None
    for a new message. A reply goes into that message's conversation and
    keeps its subject, so ``subject`` is empty; who it goes to is the
    provider's: Gmail addresses it to ``to``, or the original sender when
    that is empty, and Outlook answers the original sender only, so ``to``
    is empty there.
    """

    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    in_reply_to: str | None


class MailOutbox(Protocol):
    """Sends mail, or saves it to the mailbox's drafts, on a user's grant.

    Every method may raise one of the :class:`MailOutboxError` subclasses.
    Nothing here is retried: a send that may have gone out must not go out
    twice.
    """

    async def send(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        """Send ``mail`` from ``mailbox``."""
        ...

    async def save_draft(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        """Save ``mail`` to ``mailbox``'s drafts, for the user to send from
        the mailbox itself."""
        ...


# ── How an outbox fails ─────────────────────────────────────────────────────


class MailOutboxError(Exception):
    """Mail could not be sent or saved, or may not have been. Outboxes raise
    one of the three subclasses; the application acts on which."""


class MailOutboxUnavailable(MailOutboxError):
    """Not sent, and not the grant's fault: the service refused or could not
    be reached before anything was asked of it. Trying again may work."""


class MailAccessLost(MailOutboxError):
    """Not sent: the grant no longer allows it — revoked, lapsed, or made
    without the permission. Only connecting the mailbox again mends it."""


class MailSendUnconfirmed(MailOutboxError):
    """Asked, and no answer came back: the request timed out, the connection
    dropped, or the service failed after receiving it. The mail may have
    gone out, so it must not be sent again."""
