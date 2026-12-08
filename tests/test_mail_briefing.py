"""The emails a message points the agent at: the reminder it is told, the
references the request accepts, and how they are kept on the message."""

import pytest
from pydantic import ValidationError

from app.integrations.mail.protocol import MailProvider
from app.schemas.session import MAIL_MESSAGE_REFERENCES_MAX, MailMessageReference, MessageCreate
from app.services.mail.briefing import render_mail_reminder
from app.services.session.enqueue import user_text_block


def _reference(message_id: str, account_id: int = 3, subject: str = "Lunch") -> dict:
    return {"account_id": account_id, "message_id": message_id, "subject": subject}


def test_the_reminder_names_each_email_by_mailbox_and_id() -> None:
    reminder = render_mail_reminder(
        [(MailProvider.GMAIL, "19b1"), (MailProvider.OUTLOOK, "AAMk-1=")]
    )

    assert "(provider=gmail, message_id=19b1), (provider=outlook, message_id=AAMk-1=)" in reminder
    assert "email_read" in reminder and "email_draft" in reminder


def test_a_message_takes_each_email_once_where_first_ticked() -> None:
    message = MessageCreate(
        content="summarise",
        mail_messages=[
            _reference("a", subject="A"),
            _reference("a", account_id=4, subject="Other mailbox"),
            _reference("a", subject="A again"),
        ],
    )

    assert [(m.account_id, m.message_id, m.subject) for m in message.mail_messages] == [
        (3, "a", "A"),
        (4, "a", "Other mailbox"),
    ]


@pytest.mark.parametrize("message_id", ["", "a b", "a\n", "a}", "x" * 513])
def test_an_id_outside_the_plain_charset_is_refused(message_id: str) -> None:
    with pytest.raises(ValidationError):
        MessageCreate(content="hi", mail_messages=[_reference(message_id)])


def test_at_most_a_page_of_emails() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(
            content="hi",
            mail_messages=[_reference(f"m{i}") for i in range(MAIL_MESSAGE_REFERENCES_MAX + 1)],
        )


def test_the_emails_are_kept_on_the_text_block() -> None:
    block = user_text_block(
        "summarise",
        [],
        mail_messages=[MailMessageReference(account_id=3, message_id="a", subject="Lunch")],
    )

    assert block["mail_messages"] == [{"account_id": 3, "message_id": "a", "subject": "Lunch"}]


def test_a_plain_message_carries_no_emails_key() -> None:
    assert "mail_messages" not in user_text_block("hi", [])
