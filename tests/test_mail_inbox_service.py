"""The mail page's reading and replying: a lost grant is recorded on the
mailbox, and each failure answers the page as its own error. The inbox and
outbox are faked; their reading of Composio is ``test_mail_inbox``'s."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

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
    MailFolder,
    MailMessageNotFound,
    MailPage,
    MailProvider,
    MailSendUnconfirmed,
    MailUnavailable,
)
from app.schemas.mail import MAIL_PAGE_SIZE, MailReplyCreate
from app.services.mail import inbox as service

ACCOUNT = SimpleNamespace(
    id=3, provider=MailProvider.GMAIL, external_account_id="ca_1", external_user_id="u:7"
)


@pytest.fixture
def db(monkeypatch) -> MagicMock:
    monkeypatch.setattr(service.accounts, "get_account", AsyncMock(return_value=ACCOUNT))
    monkeypatch.setattr(service.accounts, "mark_access_lost", AsyncMock())
    monkeypatch.setattr(service, "release_connection", AsyncMock())
    return MagicMock(commit=AsyncMock())


def _with_inbox(monkeypatch, **methods: AsyncMock) -> SimpleNamespace:
    inbox = SimpleNamespace(**methods)
    monkeypatch.setattr(service, "mail_inbox", lambda: inbox)
    return inbox


async def test_a_page_is_read_from_the_mailbox_a_page_at_a_time(monkeypatch, db) -> None:
    page = MailPage(items=(), next_cursor=None)
    inbox = _with_inbox(monkeypatch, list_messages=AsyncMock(return_value=page))

    assert await service.list_messages(db, 7, 3, MailFolder.SENT, query="q", cursor="c") is page

    (mailbox, folder), kwargs = inbox.list_messages.await_args
    assert (mailbox.account_id, mailbox.owner_id, folder) == ("ca_1", "u:7", MailFolder.SENT)
    assert kwargs == {"query": "q", "cursor": "c", "limit": MAIL_PAGE_SIZE}


async def test_a_lost_grant_is_recorded_on_the_mailbox(monkeypatch, db) -> None:
    _with_inbox(monkeypatch, list_messages=AsyncMock(side_effect=MailAccessLost("revoked")))

    with pytest.raises(MailAccessLostError):
        await service.list_messages(db, 7, 3, MailFolder.INBOX, query="", cursor=None)

    service.accounts.mark_access_lost.assert_awaited_once_with(db, "ca_1")
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (MailMessageNotFound("gone"), MailMessageNotFoundError),
        (MailUnavailable("down"), MailProviderUnavailableError),
    ],
)
async def test_a_read_failure_answers_as_its_own_error(monkeypatch, db, failure, error) -> None:
    _with_inbox(monkeypatch, read_message=AsyncMock(side_effect=failure))

    with pytest.raises(error):
        await service.read_message(db, 7, 3, "19b1")

    service.accounts.mark_access_lost.assert_not_awaited()


async def test_an_attachment_is_read_from_the_mailbox(monkeypatch, db) -> None:
    file = AttachmentFile(filename="a.pdf", mime_type="application/pdf", content=b"%PDF")
    inbox = _with_inbox(monkeypatch, read_attachment=AsyncMock(return_value=file))

    assert await service.read_attachment(db, 7, 3, "19b1", "att") is file

    inbox.read_attachment.assert_awaited_once()
    (mailbox, message_id, attachment_id, filename), _ = inbox.read_attachment.await_args
    assert (mailbox.account_id, message_id, attachment_id, filename) == ("ca_1", "19b1", "att", "")


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (MailAttachmentNotFound("gone"), MailAttachmentNotFoundError),
        (MailAttachmentTooLarge("big"), MailAttachmentTooLargeError),
    ],
)
async def test_an_attachment_failure_answers_as_its_own_error(
    monkeypatch, db, failure, error
) -> None:
    _with_inbox(monkeypatch, read_attachment=AsyncMock(side_effect=failure))

    with pytest.raises(error):
        await service.read_attachment(db, 7, 3, "19b1", "att")

    service.accounts.mark_access_lost.assert_not_awaited()


async def test_without_composio_nothing_is_read(monkeypatch, db) -> None:
    monkeypatch.setattr(service, "mail_inbox", lambda: None)

    with pytest.raises(MailProviderUnavailableError):
        await service.read_message(db, 7, 3, "19b1")


async def test_a_reply_answers_the_message_in_its_conversation(monkeypatch, db) -> None:
    outbox = SimpleNamespace(send=AsyncMock())
    monkeypatch.setattr(service, "mail_outbox", lambda: outbox)

    await service.reply(db, 7, 3, "19b1", "Yes")

    (_, mail), _ = outbox.send.await_args
    assert (mail.to, mail.cc, mail.subject) == ((), (), "")
    assert (mail.body, mail.in_reply_to) == ("Yes", "19b1")


async def test_a_reply_that_may_have_gone_is_never_sent_again(monkeypatch, db) -> None:
    outbox = SimpleNamespace(send=AsyncMock(side_effect=MailSendUnconfirmed("timed out")))
    monkeypatch.setattr(service, "mail_outbox", lambda: outbox)

    with pytest.raises(EmailSendUnconfirmedError):
        await service.reply(db, 7, 3, "19b1", "Yes")


@pytest.mark.parametrize("body", ["", "  \n "])
def test_a_reply_has_text(body: str) -> None:
    with pytest.raises(ValueError):
        MailReplyCreate(body=body)
