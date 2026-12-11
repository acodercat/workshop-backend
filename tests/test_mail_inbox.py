"""What :class:`ComposioMailInbox` asks Composio for, per provider and folder,
how it reads each provider's records, and how it reads a failure. The
client is faked; the slugs and arguments are the pinned toolkit versions'
(``TOOLKIT_VERSIONS``), and the records the tools' published shapes."""

import base64
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import composio_client
import httpx
import pytest

from app.integrations.mail import composio_inbox
from app.integrations.mail.composio_inbox import ComposioMailInbox
from app.integrations.mail.protocol import (
    MailAccessLost,
    MailAttachmentNotFound,
    MailAttachmentTooLarge,
    Mailbox,
    MailContact,
    MailFolder,
    MailMessageNotFound,
    MailProvider,
    MailServiceError,
    MailUnavailable,
    ReceivedAttachment,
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


def test_a_gmail_preview_reads_as_the_text_it_escapes() -> None:
    record = {**_GMAIL_RECORD, "preview": {"body": "I&#39;m in &amp; ready "}}
    assert composio_inbox.gmail_summary(record).snippet == "I'm in & ready"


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


class ToolsBySlug:
    """Answers each slug with its own result."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, slug: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((slug, arguments))
        return self.answers[slug]


def _inbox_by_slug(answers: dict[str, Any]) -> tuple[ComposioMailInbox, ToolsBySlug]:
    tools = ToolsBySlug(answers)
    client: Any = SimpleNamespace(tools=tools)
    return ComposioMailInbox(client), tools


def _b64url(text: str | bytes) -> str:
    data = text.encode() if isinstance(text, str) else text
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


_GIF = b"GIF89a\x01\x00\x01\x00"


def _gmail_html_record(html: str) -> dict[str, Any]:
    return _GMAIL_RECORD | {
        "messageText": "Friday?",
        "payload": {
            "mimeType": "multipart/related",
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {"mimeType": "text/plain", "body": {"data": _b64url("Friday?")}},
                        {
                            "mimeType": "text/html",
                            "headers": [
                                {"name": "Content-Type", "value": 'text/html; charset="UTF-8"'}
                            ],
                            "body": {"data": _b64url(html)},
                        },
                    ],
                },
                {
                    "mimeType": "image/gif",
                    "filename": "logo.gif",
                    "headers": [{"name": "Content-ID", "value": "<logo@1>"}],
                    "body": {"attachmentId": "ANGj-1", "size": len(_GIF)},
                },
            ],
        },
    }


async def test_a_gmail_html_body_is_shown_with_its_embedded_images(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        assert url == "https://composio.example/logo"
        return _GIF

    monkeypatch.setattr(composio_inbox, "_download", download)
    inbox, tools = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(
                _gmail_html_record('<p>Friday?</p><img src="cid:logo@1">')
            ),
            "GMAIL_GET_ATTACHMENT": _ok(
                {"file": {"s3url": "https://composio.example/logo", "mimetype": "image/gif"}}
            ),
        }
    )

    message = await inbox.read_message(GMAIL, "19b1")

    assert tools.calls[1] == (
        "GMAIL_GET_ATTACHMENT",
        {"message_id": "19b1", "attachment_id": "ANGj-1", "file_name": "logo.gif"},
    )
    assert message.html is not None
    gif = base64.b64encode(_GIF).decode()
    assert message.html.html == f'<p>Friday?</p><img src="data:image/gif;base64,{gif}">'
    assert message.body == "Friday?"
    # The image the body shows is not listed again as an attachment.
    assert message.attachments == ()


async def test_an_image_that_cannot_be_had_leaves_the_mail_shown(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(composio_inbox, "_download", download)
    inbox, _ = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(
                _gmail_html_record('<p>Hi</p><img src="cid:logo@1">')
            ),
            "GMAIL_GET_ATTACHMENT": _ok({"file": {"s3url": "https://composio.example/x"}}),
        }
    )

    message = await inbox.read_message(GMAIL, "19b1")

    assert message.html is not None
    assert message.html.html == "<p>Hi</p><img>"


async def test_an_outlook_html_body_takes_its_images_from_the_attachment_list() -> None:
    resource = _OUTLOOK_RESOURCE | {
        "body": {"contentType": "html", "content": '<p>Budget</p><img src="cid:chart@2">'},
    }
    inbox, tools = _inbox_by_slug(
        {
            "OUTLOOK_GET_MESSAGE": _ok(resource),
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": _ok(
                {
                    "value": [
                        {
                            "isInline": True,
                            "contentId": "chart@2",
                            "contentType": "image/gif",
                            "contentBytes": base64.b64encode(_GIF).decode(),
                        },
                        {
                            "id": "att-budget",
                            "name": "budget.pdf",
                            "size": 5,
                            "contentType": "application/pdf",
                            "contentBytes": "JVBERi0=",
                        },
                    ]
                }
            ),
        }
    )

    message = await inbox.read_message(OUTLOOK, "AAMk-1=")

    assert tools.calls[1] == (
        "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS",
        {"message_id": "AAMk-1=", "response_detail": "full"},
    )
    assert message.html is not None
    assert "data:image/gif;base64," in message.html.html
    assert message.body == "Budget"
    assert message.attachments == (
        ReceivedAttachment(
            filename="budget.pdf", mime_type="application/pdf", size_bytes=5, id="att-budget"
        ),
    )


async def test_a_body_without_embedded_images_asks_for_no_attachments() -> None:
    resource = _OUTLOOK_RESOURCE | {
        "body": {
            "contentType": "html",
            "content": '<p>See <img src="https://t.example/a.png"></p>',
        },
    }
    inbox, tools = _inbox_by_slug({"OUTLOOK_GET_MESSAGE": _ok(resource)})

    message = await inbox.read_message(OUTLOOK, "AAMk-1=")

    assert [slug for slug, _ in tools.calls] == ["OUTLOOK_GET_MESSAGE"]
    assert message.html is not None
    assert message.html.remote_images


async def test_an_answer_naming_no_download_leaves_the_mail_shown() -> None:
    # No URL to fetch is a missing image, not a failed read.
    inbox, _ = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(
                _gmail_html_record('<p>Hi</p><img src="cid:logo@1">')
            ),
            "GMAIL_GET_ATTACHMENT": _ok({"file": {}}),
        }
    )

    message = await inbox.read_message(GMAIL, "19b1")

    assert message.html is not None
    assert message.html.html == "<p>Hi</p><img>"


async def test_a_gmail_messages_files_are_listed_by_name() -> None:
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "application/pdf",
            "filename": "minutes.pdf",
            "body": {"attachmentId": "ANGj-2", "size": 2048},
        }
    )
    inbox, tools = _inbox_by_slug({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record)})

    message = await inbox.read_message(GMAIL, "19b1")

    # Listing them costs no call; an image the body does not show is a file.
    assert [slug for slug, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]
    assert message.attachments == (
        ReceivedAttachment(
            filename="logo.gif", mime_type="image/gif", size_bytes=len(_GIF), id="ANGj-1"
        ),
        ReceivedAttachment(
            filename="minutes.pdf", mime_type="application/pdf", size_bytes=2048, id="ANGj-2"
        ),
    )


async def test_an_outlook_messages_files_are_listed_without_their_bytes() -> None:
    resource = _OUTLOOK_RESOURCE | {"hasAttachments": True}
    inbox, tools = _inbox_by_slug(
        {
            "OUTLOOK_GET_MESSAGE": _ok(resource),
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": _ok(
                {
                    "value": [
                        {
                            "id": "att-plan",
                            "name": "plan.xlsx",
                            "size": 900,
                            "contentType": "application/x",
                        }
                    ]
                }
            ),
        }
    )

    message = await inbox.read_message(OUTLOOK, "AAMk-1=")

    assert tools.calls[1] == (
        "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS",
        {"message_id": "AAMk-1=", "response_detail": "minimal"},
    )
    assert message.attachments == (
        ReceivedAttachment(
            filename="plan.xlsx", mime_type="application/x", size_bytes=900, id="att-plan"
        ),
    )


async def test_a_list_that_cannot_be_had_leaves_the_mail_shown() -> None:
    resource = _OUTLOOK_RESOURCE | {"hasAttachments": True}
    inbox, _ = _inbox_by_slug(
        {
            "OUTLOOK_GET_MESSAGE": _ok(resource),
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": {"successful": False, "error": "boom"},
        }
    )

    message = await inbox.read_message(OUTLOOK, "AAMk-1=")

    assert message.summary.id == "AAMk-1="
    assert message.attachments == ()


async def test_an_embedded_image_that_cannot_be_shown_is_listed(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(composio_inbox, "_download", download)
    inbox, _ = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(
                _gmail_html_record('<p>Hi</p><img src="cid:logo@1">')
            ),
            "GMAIL_GET_ATTACHMENT": _ok({"file": {"s3url": "https://composio.example/x"}}),
        }
    )

    message = await inbox.read_message(GMAIL, "19b1")

    # Not in the body, so not hidden: the user still learns it is there.
    assert [file.filename for file in message.attachments] == ["logo.gif"]
    assert message.attachments[0].id == "ANGj-1"


async def test_a_gmail_attachment_held_inline_is_decoded() -> None:
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "text/plain",
            "filename": "note.txt",
            "body": {"attachmentId": "ANGj-3", "data": _b64url("hello"), "size": 5},
        }
    )
    inbox, tools = _inbox_by_slug({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record)})

    file = await inbox.read_attachment(GMAIL, "19b1", "ANGj-3")

    assert file.content == b"hello"
    assert (file.filename, file.mime_type) == ("note.txt", "text/plain")
    assert [slug for slug, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]


async def test_a_gmail_attachment_is_read_from_its_download(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        assert url == "https://composio.example/minutes"
        return b"%PDF"

    monkeypatch.setattr(composio_inbox, "_read_https", download)
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "application/pdf",
            "filename": "minutes.pdf",
            "body": {"attachmentId": "ANGj-2", "size": 4},
        }
    )
    inbox, tools = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record),
            "GMAIL_GET_ATTACHMENT": _ok(
                {
                    "file": {
                        "s3url": "https://composio.example/minutes",
                        "mimetype": "application/pdf",
                    }
                }
            ),
        }
    )

    file = await inbox.read_attachment(GMAIL, "19b1", "ANGj-2")

    assert file.content == b"%PDF"
    assert file.mime_type == "application/pdf"
    assert tools.calls[1] == (
        "GMAIL_GET_ATTACHMENT",
        {"message_id": "19b1", "attachment_id": "ANGj-2", "file_name": "minutes.pdf"},
    )


async def test_an_attachment_past_the_cap_is_refused_before_it_is_fetched() -> None:
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "application/pdf",
            "filename": "big.pdf",
            "body": {"attachmentId": "ANGj-9", "size": 26 * 1024 * 1024},
        }
    )
    inbox, tools = _inbox_by_slug({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record)})

    with pytest.raises(MailAttachmentTooLarge):
        await inbox.read_attachment(GMAIL, "19b1", "ANGj-9")

    assert [slug for slug, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]


async def test_an_unknown_attachment_is_not_on_the_message() -> None:
    inbox, _ = _inbox_by_slug(
        {"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(_gmail_html_record("<p>Hi</p>"))}
    )

    with pytest.raises(MailAttachmentNotFound):
        await inbox.read_attachment(GMAIL, "19b1", "nope")


async def test_an_outlook_attachment_is_read_by_its_id(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        assert url == "https://composio.example/plan"
        return b"xlsx"

    monkeypatch.setattr(composio_inbox, "_read_https", download)
    inbox, tools = _inbox_by_slug(
        {
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": _ok(
                {
                    "value": [
                        {
                            "id": "att-1",
                            "name": "plan.xlsx",
                            "size": 4,
                            "contentType": "application/vnd.ms-excel",
                        }
                    ]
                }
            ),
            "OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT": _ok(
                {
                    "file": {
                        "s3url": "https://composio.example/plan",
                        "mimetype": "application/vnd.ms-excel",
                    }
                }
            ),
        }
    )

    file = await inbox.read_attachment(OUTLOOK, "AAMk-1=", "att-1")

    assert file.content == b"xlsx"
    assert (file.filename, file.mime_type) == ("plan.xlsx", "application/vnd.ms-excel")
    assert tools.calls[0] == (
        "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS",
        {"message_id": "AAMk-1=", "response_detail": "minimal"},
    )
    assert tools.calls[1] == (
        "OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT",
        {"message_id": "AAMk-1=", "attachment_id": "att-1", "file_name": "plan.xlsx"},
    )


async def test_an_outlook_attachment_answer_may_carry_its_bytes() -> None:
    inbox, _ = _inbox_by_slug(
        {
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": _ok(
                {"value": [{"id": "att-2", "name": "minutes.pdf", "size": 4}]}
            ),
            "OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT": _ok(
                {
                    "contentBytes": base64.b64encode(b"%PDF").decode(),
                    "contentType": "application/pdf",
                }
            ),
        }
    )

    file = await inbox.read_attachment(OUTLOOK, "AAMk-1=", "att-2")

    assert file.content == b"%PDF"
    assert file.mime_type == "application/pdf"


async def test_a_gmail_attachment_is_found_by_its_name_when_its_id_changed(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        return b"%PDF"

    monkeypatch.setattr(composio_inbox, "_read_https", download)
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "application/pdf",
            "filename": "minutes.pdf",
            "body": {"attachmentId": "ANGj-fresh", "size": 4},
        }
    )
    inbox, tools = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record),
            "GMAIL_GET_ATTACHMENT": _ok({"file": {"s3url": "https://composio.example/minutes"}}),
        }
    )

    file = await inbox.read_attachment(GMAIL, "19b1", "ANGj-stale", "minutes.pdf")

    assert file.content == b"%PDF"
    assert tools.calls[1][1]["attachment_id"] == "ANGj-fresh"


async def test_a_gmail_attachment_id_may_live_only_on_the_list(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        return b"%PDF"

    monkeypatch.setattr(composio_inbox, "_read_https", download)
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {"mimeType": "application/pdf", "filename": "minutes.pdf", "body": {"size": 4}}
    )
    record["attachmentList"] = [{"filename": "minutes.pdf", "attachmentId": "ANGj-2"}]
    inbox, tools = _inbox_by_slug(
        {
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record),
            "GMAIL_GET_ATTACHMENT": _ok({"file": {"s3url": "https://composio.example/minutes"}}),
        }
    )

    message = await inbox.read_message(GMAIL, "19b1")
    listed = next(item for item in message.attachments if item.filename == "minutes.pdf")
    assert listed.id == "ANGj-2"

    file = await inbox.read_attachment(GMAIL, "19b1", "ANGj-stale", "minutes.pdf")

    assert file.content == b"%PDF"
    assert tools.calls[-1][1]["attachment_id"] == "ANGj-2"


async def test_a_different_filename_is_not_that_attachment() -> None:
    record = _gmail_html_record("<p>Hi</p>")
    record["payload"]["parts"].append(
        {
            "mimeType": "application/pdf",
            "filename": "minutes.pdf",
            "body": {"attachmentId": "ANGj-2", "size": 4},
        }
    )
    inbox, tools = _inbox_by_slug({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ok(record)})

    with pytest.raises(MailAttachmentNotFound):
        await inbox.read_attachment(GMAIL, "19b1", "nope", "other.pdf")

    assert [slug for slug, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]


async def test_an_outlook_attachment_without_an_id_on_the_list_still_downloads(monkeypatch) -> None:
    async def download(http: httpx.AsyncClient, url: str) -> bytes:
        return b"xlsx"

    monkeypatch.setattr(composio_inbox, "_read_https", download)
    inbox, tools = _inbox_by_slug(
        {
            "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS": _ok(
                {
                    "value": [
                        {"name": "plan.xlsx", "size": 4, "contentType": "application/vnd.ms-excel"}
                    ]
                }
            ),
            "OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT": _ok(
                {"file": {"s3url": "https://composio.example/plan"}}
            ),
        }
    )

    file = await inbox.read_attachment(OUTLOOK, "AAMk-1=", "att-1", "plan.xlsx")

    assert file.content == b"xlsx"
    assert file.filename == "plan.xlsx"
    assert tools.calls[1][1]["attachment_id"] == "att-1"
