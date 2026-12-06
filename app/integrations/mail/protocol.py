"""The contract between the application and whatever sends mail for it.

Which mailboxes a user can connect (:class:`MailProvider`), and the
:class:`MailOutbox` that sends or saves what the user approved, failing in
three ways the application must tell apart. The outbox is a boundary of its
own because those outcomes are mail's, not its implementation's; granting
access is Composio's shared flow (:mod:`app.services.composio_grants`).
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class MailProvider(StrEnum):
    """The mailboxes a user can connect. Values are the Postgres
    ``mail_provider`` enum's."""

    GMAIL = "GMAIL"
    OUTLOOK = "OUTLOOK"


@dataclass(frozen=True)
class Mailbox:
    """One user's mailbox, as the grant holder names it."""

    provider: MailProvider
    # The grant holder's id for the grant — a Composio connected account.
    account_id: str
    # The grant holder's id for the user the grant was made for.
    owner_id: str


@dataclass(frozen=True)
class MailAttachment:
    """A file that goes out with a message."""

    filename: str
    mime_type: str
    content: bytes


@dataclass(frozen=True)
class OutgoingMail:
    """A message the user has approved, as plain text.

    ``in_reply_to`` is the provider's id of the message this answers, or None
    for a new message. A reply goes into that message's conversation and
    keeps its subject, so ``subject`` is empty; who it goes to is the
    provider's: Gmail addresses it to ``to``, or the original sender when
    that is empty, and Outlook answers the original sender only, so ``to``
    is empty there.

    Every message can carry ``attachments`` but one: Outlook saves a reply to
    its drafts without them (:func:`saves_with_attachments`).
    """

    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    in_reply_to: str | None
    attachments: tuple[MailAttachment, ...] = ()


def saves_with_attachments(provider: MailProvider, *, reply: bool) -> bool:
    """Whether ``provider`` saves this kind of message to its drafts with
    attachments. Outlook's reply draft is the one that takes none."""
    return not (reply and provider is MailProvider.OUTLOOK)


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
