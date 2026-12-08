"""What :class:`ComposioMailInbox` asks Composio for, per provider and folder,
how it reads each provider's records, and how it reads a failure. The
client is faked; the slugs and arguments are the pinned toolkit versions'
(``TOOLKIT_VERSIONS``), and the records the tools' published shapes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import composio_client
import httpx
import pytest

from app.integrations.mail.composio_inbox import ComposioMailInbox
from app.integrations.mail.protocol import (
    MailAccessLost,
    Mailbox,
    MailContact,
    MailFolder,
    MailMessageNotFound,
    MailProvider,
    MailServiceError,
    MailUnavailable,
)

GMAIL = Mailbox(provider=MailProvider.GMAIL, account_id="ca_1", owner_id="u:7")
OUTLOOK = Mailbox(provider=MailProvider.OUTLOOK, account_id="ca_2", owner_id="u:7")


class FakeTools:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, slug: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((slug, arguments))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _inbox(answer: Any) -> tuple[ComposioMailInbox, FakeTools]:
    tools = FakeTools(answer)
    client: Any = SimpleNamespace(tools=tools)
    return ComposioMailInbox(client), tools


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"successful": True, "data": data, "error": None}


_GMAIL_RECORD = {
    "messageId": "19b1",
    "sender": "Ann Lee <ann@example.com>",
    "to": "me@example.com, Bo <bo@example.com>",
    "subject": "Lunch",
    "messageTimestamp": "2026-12-08T02:16:00Z",
    "labelIds": ["INBOX", "UNREAD"],
    "preview": {"body": " Friday? "},
    "attachmentList": [{"filename": "menu.pdf"}],
}

_OUTLOOK_RESOURCE = {
    "id": "AAMk-1=",
    "subject": "Budget",
    "from": {"emailAddress": {"name": "Cy", "address": "cy@example.com"}},
    "toRecipients": [{"emailAddress": {"name": "", "address": "me@example.com"}}],
    "receivedDateTime": "2026-12-07T09:16:00Z",
    "isRead": True,
    "bodyPreview": "Numbers attached",
    "hasAttachments": False,
}


async def test_a_gmail_folder_is_a_search_paged_by_gmails_token() -> None:
    inbox, tools = _inbox(_ok({"messages": [_GMAIL_RECORD], "nextPageToken": "p2"}))

    page = await inbox.list_messages(
        GMAIL, MailFolder.SENT, query="from:ann", cursor="p1", limit=10
    )

    ((slug, arguments),) = tools.calls
    assert slug == "GMAIL_FETCH_EMAILS"
    assert arguments["query"] == "in:sent from:ann"
    assert (arguments["max_results"], arguments["page_token"]) == (10, "p1")
    assert arguments["include_payload"] is False
    assert page.next_cursor == "p2"
    (message,) = page.items
    assert message.id == "19b1"
    assert message.sender == MailContact(name="Ann Lee", address="ann@example.com")
    assert message.recipients == (
        MailContact(name="", address="me@example.com"),
        MailContact(name="Bo", address="bo@example.com"),
    )
    assert message.received_at == datetime(2026, 12, 8, 2, 16, tzinfo=UTC)
    assert (message.snippet, message.unread, message.has_attachments) == ("Friday?", True, True)


async def test_the_first_page_names_no_token_and_the_last_none_after() -> None:
    inbox, tools = _inbox(_ok({"messages": [], "nextPageToken": ""}))

    page = await inbox.list_messages(GMAIL, MailFolder.INBOX, query="", cursor=None, limit=10)

    ((_, arguments),) = tools.calls
    assert arguments["query"] == "in:inbox"
    assert "page_token" not in arguments
    assert (page.items, page.next_cursor) == ((), None)


async def test_an_outlook_folder_is_listed_by_name_and_searched_within() -> None:
    inbox, tools = _inbox(_ok({"value": [_OUTLOOK_RESOURCE], "next_page_token": "n2"}))

    page = await inbox.list_messages(
        OUTLOOK, MailFolder.SENT, query="budget", cursor="n1", limit=10
    )

    ((slug, arguments),) = tools.calls
    assert slug == "OUTLOOK_LIST_MESSAGES"
    assert (arguments["folder"], arguments["top"]) == ("sentitems", 10)
    assert (arguments["search"], arguments["page_token"]) == ("budget", "n1")
    assert page.next_cursor == "n2"
    (message,) = page.items
    assert message.sender == MailContact(name="Cy", address="cy@example.com")
    assert (message.unread, message.has_attachments) == (False, False)


async def test_an_unsearched_outlook_folder_sends_no_search() -> None:
    inbox, tools = _inbox(_ok({"value": []}))

    page = await inbox.list_messages(OUTLOOK, MailFolder.INBOX, query="", cursor=None, limit=10)

    ((_, arguments),) = tools.calls
    assert arguments["folder"] == "inbox"
    assert "search" not in arguments and "page_token" not in arguments
    assert page.next_cursor is None


async def test_a_gmail_message_is_read_in_full_with_its_cc() -> None:
    record = _GMAIL_RECORD | {
        "messageText": "<html><body><p>Friday?</p><p>At noon</p></body></html>",
        "payload": {"headers": [{"name": "CC", "value": "Dee <dee@example.com>"}]},
    }
    inbox, tools = _inbox(_ok(record))

    message = await inbox.read_message(GMAIL, "19b1")

    assert tools.calls == [
        ("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", {"message_id": "19b1", "format": "full"})
    ]
    assert message.body == "Friday?\n\nAt noon"
    assert message.cc == (MailContact(name="Dee", address="dee@example.com"),)


async def test_an_outlook_message_is_read_with_its_body_as_text() -> None:
    resource = _OUTLOOK_RESOURCE | {
        "body": {"contentType": "text", "content": "Numbers attached.\n\nCy"},
        "ccRecipients": [{"emailAddress": {"address": "dee@example.com"}}],
    }
    inbox, _ = _inbox(_ok(resource))

    message = await inbox.read_message(OUTLOOK, "AAMk-1=")

    assert message.body == "Numbers attached.\n\nCy"
    assert message.cc == (MailContact(name="", address="dee@example.com"),)


async def test_a_record_missing_fields_is_listed_with_what_it_has() -> None:
    inbox, _ = _inbox(_ok({"messages": [{"messageId": "x", "labelIds": "UNREAD"}]}))

    (message,) = (
        await inbox.list_messages(GMAIL, MailFolder.INBOX, query="", cursor=None, limit=10)
    ).items

    assert (message.sender, message.received_at, message.unread) == (None, None, False)


_REQUEST = httpx.Request("POST", "https://backend.composio.dev")


@pytest.mark.parametrize(
    ("answer", "reading", "failure"),
    [
        ({"successful": False, "data": {"status_code": 401}, "error": "x"}, False, MailAccessLost),
        (
            {"successful": False, "data": {"status_code": 403}, "error": "insufficient scope"},
            False,
            MailAccessLost,
        ),
        ({"successful": False, "data": {}, "error": "invalid_grant"}, False, MailAccessLost),
        (
            {"successful": False, "data": {"status_code": 404}, "error": "x"},
            True,
            MailMessageNotFound,
        ),
        (
            {"successful": False, "data": {"status_code": 400}, "error": "x"},
            True,
            MailMessageNotFound,
        ),
        # Only reading one message can find none.
        ({"successful": False, "data": {"status_code": 404}, "error": "x"}, False, MailUnavailable),
        ({"successful": False, "data": {"status_code": 500}, "error": "x"}, True, MailUnavailable),
        ({"successful": True, "data": None, "error": None}, True, MailUnavailable),
        ({"successful": True, "data": {}, "error": None}, False, MailUnavailable),
        (composio_client.APITimeoutError(_REQUEST), False, MailUnavailable),
    ],
)
async def test_a_failure_says_whose_it_is(
    answer: Any, reading: bool, failure: type[MailServiceError]
) -> None:
    inbox, _ = _inbox(answer)

    with pytest.raises(MailServiceError) as raised:
        if reading:
            await inbox.read_message(GMAIL, "19b1")
        else:
            await inbox.list_messages(GMAIL, MailFolder.INBOX, query="", cursor=None, limit=10)

    assert type(raised.value) is failure
