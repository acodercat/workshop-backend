"""The contract between the application and whatever reads and sends mail
for it.

Which mailboxes a user can connect (:class:`MailProvider`), the
:class:`MailInbox` that lists and reads them for the mail page, and the
:class:`MailOutbox` that sends or saves what the user approved — each
failing in ways the application must tell apart (:class:`MailServiceError`).
They are a boundary of their own because those outcomes are mail's, not its
implementation's; granting access is Composio's shared flow
(:mod:`app.services.composio_grants`).
"""

from dataclasses import dataclass
from datetime import datetime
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


class MailFolder(StrEnum):
    """The folders the mail page lists."""

    INBOX = "inbox"
    SENT = "sent"


@dataclass(frozen=True)
class MailContact:
    """A sender or recipient. Either part may be empty, never both."""

    name: str
    address: str


@dataclass(frozen=True)
class MailSummary:
    """A message as a folder lists it."""

    id: str
    sender: MailContact | None
    recipients: tuple[MailContact, ...]
    subject: str
    # The opening of the body, as the provider previews it.
    snippet: str
    # None when the provider reports no time it can be read as.
    received_at: datetime | None
    unread: bool
    has_attachments: bool


@dataclass(frozen=True)
class MailHtml:
    """An HTML body made safe to show, its embedded images written in."""

    html: str
    # Whether it shows an image from elsewhere, which the page holds back.
    remote_images: bool


@dataclass(frozen=True)
class ReceivedAttachment:
    """A file attached to a message read, as the mail page lists it.

    ``id`` is the provider's id for fetching its bytes. Empty when the file
    cannot be fetched — an embedded item, or a part that named no id.
    """

    filename: str
    mime_type: str
    size_bytes: int | None
    id: str = ""


@dataclass(frozen=True)
class AttachmentFile:
    """One attachment's bytes, fetched for the page to preview or save."""

    filename: str
    mime_type: str
    content: bytes


@dataclass(frozen=True)
class MailMessage:
    """A message read in full: its body as plain text, and as HTML safe to
    show when it has an HTML body; and its attachments, less the images
    that HTML shows."""

    summary: MailSummary
    cc: tuple[MailContact, ...]
    body: str
    html: MailHtml | None
    attachments: tuple[ReceivedAttachment, ...]


@dataclass(frozen=True)
class MailPage:
    """A page of a folder, newest first, and where the next one starts —
    the provider's own token, None on the last page."""

    items: tuple[MailSummary, ...]
    next_cursor: str | None


class MailInbox(Protocol):
    """Reads a mailbox, for the user who owns it. Read-only: opening a
    message does not mark it read.

    Every method may raise :class:`MailUnavailable` or
    :class:`MailAccessLost`; reading one message also
    :class:`MailMessageNotFound`. Fetching one file also
    :class:`MailAttachmentNotFound` and :class:`MailAttachmentTooLarge`.
    """

    async def list_messages(
        self,
        mailbox: Mailbox,
        folder: MailFolder,
        *,
        query: str,
        cursor: str | None,
        limit: int,
    ) -> MailPage:
        """A page of ``folder``, of the messages matching ``query`` (the
        provider's search words; all of them when empty), starting at
        ``cursor`` — a page's ``next_cursor``, or None for the first."""
        ...

    async def read_message(self, mailbox: Mailbox, message_id: str) -> MailMessage:
        """One message, by the id a listing gave."""
        ...

    async def read_attachment(
        self, mailbox: Mailbox, message_id: str, attachment_id: str, filename: str = ""
    ) -> AttachmentFile:
        """One file of a message, by the id :meth:`read_message` listed, or
        by ``filename`` when that id is not on a fresh read of the message.
        Its bytes, not a URL: the provider's download address stays here."""
        ...


class MailOutbox(Protocol):
    """Sends mail, or saves it to the mailbox's drafts, on a user's grant.

    Every method may raise one of the :class:`MailServiceError` subclasses.
    Nothing here is retried: a send that may have gone out must not go out
    twice. Both methods return the recipient addresses the message was
    addressed to when the outbox knows them (for example, a Gmail reply whose
    recipient was resolved from the original message), or ``None`` when the
    provider decides on its own without reporting them (an Outlook reply).
    """

    async def send(self, mailbox: Mailbox, mail: OutgoingMail) -> tuple[str, ...] | None:
        """Send ``mail`` from ``mailbox``."""
        ...

    async def save_draft(self, mailbox: Mailbox, mail: OutgoingMail) -> tuple[str, ...] | None:
        """Save ``mail`` to ``mailbox``'s drafts, for the user to send from
        the mailbox itself."""
        ...


# ── How mail fails ──────────────────────────────────────────────────────────


class MailServiceError(Exception):
    """Mail could not be read, sent or saved, or may not have been sent. The
    inbox and the outbox raise the subclasses; the application acts on
    which."""


class MailUnavailable(MailServiceError):
    """Nothing was done, and not the grant's fault: the service refused or
    could not be reached. Trying again may work."""


class MailAccessLost(MailServiceError):
    """Nothing was done: the grant no longer allows it — revoked, lapsed, or
    made without the permission. Only connecting the mailbox again mends
    it."""


class MailMessageNotFound(MailServiceError):
    """No message under that id in the mailbox: deleted since it was
    listed, or not an id of the provider's."""


class MailAttachmentNotFound(MailServiceError):
    """No file under that id on the message: removed since it was listed,
    or not an id of one of its files."""


class MailAttachmentTooLarge(MailServiceError):
    """The file is past the size the page will fetch. The mailbox still
    has it."""


class MailSendUnconfirmed(MailServiceError):
    """Asked, and no answer came back: the request timed out, the connection
    dropped, or the service failed after receiving it. The mail may have
    gone out, so it must not be sent again."""
