"""The mail page's own reading of a user's mailbox, and the replies they
write there themselves.

The agent reads mail through the worker's tools; the page lists a folder,
opens a message and sends the user's reply through the deployment's
:class:`~app.integrations.mail.protocol.MailInbox` and
:class:`~app.integrations.mail.protocol.MailOutbox`. A reply written here is
the user's own, sent on their click — like a draft card's, the only way mail
leaves their mailbox. It is not recorded beside the drafts the agent
proposed: it is in the mailbox's sent folder.

Each call releases the database connection before asking the provider,
which answers in its own time.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.database import release_connection
from app.errors import (
    EmailSendUnconfirmedError,
    MailAccessLostError,
    MailAttachmentNotFoundError,
    MailAttachmentTooLargeError,
    MailMessageNotFoundError,
    MailProviderUnavailableError,
)
from app.integrations.mail.protocol import (
    AttachmentFile,
    MailAccessLost,
    MailAttachmentNotFound,
    MailAttachmentTooLarge,
    Mailbox,
    MailFolder,
    MailInbox,
    MailMessage,
    MailMessageNotFound,
    MailOutbox,
    MailPage,
    MailSendUnconfirmed,
    MailServiceError,
    OutgoingMail,
)
from app.models.mail_account import MailAccount
from app.schemas.mail import MAIL_PAGE_SIZE
from app.services.mail import accounts
from app.services.mail.deployment import mail_inbox, mail_outbox

logger = logging.getLogger(__name__)


async def list_messages(
    db: AsyncSession,
    user_id: int,
    account_id: int,
    folder: MailFolder,
    *,
    query: str,
    cursor: str | None,
) -> MailPage:
    """A page of the user's mailbox ``account_id``'s ``folder``, of the
    messages matching ``query``, from ``cursor``.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
        MailAccessLostError: the grant no longer allows it; the mailbox is
            marked to be connected again.
        MailProviderUnavailableError: the provider could not be asked.
    """
    inbox = _inbox()
    account, mailbox = await _open(db, user_id, account_id)
    try:
        return await inbox.list_messages(
            mailbox, folder, query=query, cursor=cursor, limit=MAIL_PAGE_SIZE
        )
    except MailServiceError as error:
        raise await _failure(db, account, error) from error


async def read_message(
    db: AsyncSession, user_id: int, account_id: int, message_id: str
) -> MailMessage:
    """One message in the user's mailbox ``account_id``.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
        MailMessageNotFoundError: no such message in it.
        MailAccessLostError: as :func:`list_messages`.
        MailProviderUnavailableError: as :func:`list_messages`.
    """
    inbox = _inbox()
    account, mailbox = await _open(db, user_id, account_id)
    try:
        return await inbox.read_message(mailbox, message_id)
    except MailServiceError as error:
        raise await _failure(db, account, error) from error


async def read_attachment(
    db: AsyncSession,
    user_id: int,
    account_id: int,
    message_id: str,
    attachment_id: str,
    filename: str = "",
) -> AttachmentFile:
    """One file of a message in the user's mailbox ``account_id``.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
        MailMessageNotFoundError: no such message in it.
        MailAttachmentNotFoundError: no such file on the message.
        MailAttachmentTooLargeError: past the size the page will fetch.
        MailAccessLostError: as :func:`list_messages`.
        MailProviderUnavailableError: as :func:`list_messages`.
    """
    inbox = _inbox()
    account, mailbox = await _open(db, user_id, account_id)
    try:
        return await inbox.read_attachment(mailbox, message_id, attachment_id, filename)
    except MailServiceError as error:
        raise await _failure(db, account, error) from error


async def reply(
    db: AsyncSession, user_id: int, account_id: int, message_id: str, text: str
) -> None:
    """Send ``text``, the user's reply to message ``message_id``, to its
    sender in its conversation.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
        MailAccessLostError: as :func:`list_messages`; nothing was sent.
        MailProviderUnavailableError: nothing was sent; try again.
        EmailSendUnconfirmedError: it may have been sent; never again.
    """
    outbox = _outbox()
    account, mailbox = await _open(db, user_id, account_id)
    mail = OutgoingMail(to=(), cc=(), subject="", body=text, in_reply_to=message_id)
    try:
        await outbox.send(mailbox, mail)
    except MailServiceError as error:
        raise await _failure(db, account, error) from error


def _inbox() -> MailInbox:
    inbox = mail_inbox()
    if inbox is None:
        raise MailProviderUnavailableError("Mail cannot be read here")
    return inbox


def _outbox() -> MailOutbox:
    outbox = mail_outbox()
    if outbox is None:
        raise MailProviderUnavailableError("Mail cannot be sent here")
    return outbox


async def _open(db: AsyncSession, user_id: int, account_id: int) -> tuple[MailAccount, Mailbox]:
    """The user's mailbox ``account_id``, with the database connection given
    back for the provider's round trip."""
    account = await accounts.get_account(db, user_id, account_id)
    await release_connection(db)
    mailbox = Mailbox(
        provider=account.provider,
        account_id=account.external_account_id,
        owner_id=account.external_user_id,
    )
    return account, mailbox


async def _failure(db: AsyncSession, account: MailAccount, error: MailServiceError) -> Exception:
    """The error the page is answered with for ``error``. A grant found lost
    is recorded on the mailbox first, as the draft cards and the agent's
    reads do."""
    logger.warning("Mailbox %s: %s", account.id, error)
    match error:
        case MailAccessLost():
            await accounts.mark_access_lost(db, account.external_account_id)
            await db.commit()
            return MailAccessLostError(str(error))
        case MailMessageNotFound():
            return MailMessageNotFoundError(str(error))
        case MailAttachmentNotFound():
            return MailAttachmentNotFoundError(str(error))
        case MailAttachmentTooLarge():
            return MailAttachmentTooLargeError(str(error))
        case MailSendUnconfirmed():
            return EmailSendUnconfirmedError(str(error))
        case _:
            return MailProviderUnavailableError(str(error))
