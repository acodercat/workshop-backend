"""What :class:`ComposioMailOutbox` asks Composio for, per provider and kind of
message, and how it reads a failure — above all, whether the mail may have
gone out. The client is faked; the slugs and
arguments are the pinned toolkit versions' (``TOOLKIT_VERSIONS``)."""

from types import SimpleNamespace
from typing import Any

import composio_client
import httpx
import pytest

from app.integrations.mail import composio_outbox
from app.integrations.mail.composio_outbox import ComposioMailOutbox
from app.integrations.mail.protocol import (
    MailAccessLost,
    MailAttachment,
    Mailbox,
    MailProvider,
    MailSendUnconfirmed,
    MailServiceError,
    MailUnavailable,
    OutgoingMail,
)

GMAIL = Mailbox(provider=MailProvider.GMAIL, account_id="ca_1", owner_id="u:7")
OUTLOOK = Mailbox(provider=MailProvider.OUTLOOK, account_id="ca_2", owner_id="u:7")


class FakeTools:
    def __init__(
        self, answers: dict[str, Any] | None = None, definition: Exception | None = None
    ) -> None:
        self.answers = answers or {}
        self.definition = definition
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def get(self, user_id: str, *, slug: str) -> list[Any]:
        if self.definition is not None:
            raise self.definition
        return []

    def execute(self, slug: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((slug, arguments, kwargs))
        answer = self.answers.get(slug, {"successful": True, "data": {}, "error": None})
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeFiles:
    """Composio's presigning endpoint: a key and URL per file asked for."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []

    def create_presigned_url(self, **fields: Any) -> Any:
        self.asked.append(fields)
        name = fields["filename"]
        return SimpleNamespace(key=f"req/{name}", new_presigned_url=f"https://storage.test/{name}")


def _outbox(
    answers: dict[str, Any] | None = None, definition: Exception | None = None
) -> tuple[ComposioMailOutbox, FakeTools]:
    tools = FakeTools(answers, definition)
    http = SimpleNamespace(files=FakeFiles())
    client: Any = SimpleNamespace(tools=tools, client=http)
    return ComposioMailOutbox(client), tools


@pytest.fixture
def uploads(monkeypatch) -> list[httpx.Request]:
    """Composio's storage, taking every upload; the requests it took."""
    received: list[httpx.Request] = []

    def take(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(200)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        composio_outbox.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(take), **kwargs),
    )
    return received


REPORT = MailAttachment(filename="report.pdf", mime_type="application/pdf", content=b"%PDF-1")


def _mail(**overrides: Any) -> OutgoingMail:
    fields = {
        "to": ("ann@example.com", "bo@example.com"),
        "cc": ("cy@example.com",),
        "subject": "Lunch",
        "body": "Friday?",
        "in_reply_to": None,
    } | overrides
    return OutgoingMail(**fields)


_ORIGINAL = {
    "successful": True,
    "data": {"threadId": "t1", "sender": "Ann Lee <ann@example.com>"},
    "error": None,
}


async def test_gmail_sends_a_new_message_on_the_users_grant():
    outbox, tools = _outbox()

    await outbox.send(GMAIL, _mail())

    slug, arguments, kwargs = tools.calls[0]
    assert slug == "GMAIL_SEND_EMAIL"
    assert arguments["recipient_email"] == "ann@example.com"
    assert arguments["extra_recipients"] == ["bo@example.com"]
    assert arguments["cc"] == ["cy@example.com"]
    assert kwargs == {"connected_account_id": "ca_1", "user_id": "u:7"}


async def test_a_gmail_reply_goes_to_the_thread_it_looked_up():
    outbox, tools = _outbox({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ORIGINAL})

    resolved = await outbox.send(GMAIL, _mail(to=(), subject="", in_reply_to="m1"))

    (fetch, fetch_args, _), (slug, arguments, _) = tools.calls
    assert (fetch, fetch_args["message_id"]) == ("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", "m1")
    assert slug == "GMAIL_REPLY_TO_THREAD"
    assert arguments["thread_id"] == "t1"
    # No one named: the original sender, as a bare address.
    assert arguments["recipient_email"] == "ann@example.com"
    assert resolved == ("ann@example.com",)


async def test_a_gmail_reply_draft_keeps_the_threads_subject():
    outbox, tools = _outbox({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ORIGINAL})

    resolved = await outbox.save_draft(GMAIL, _mail(subject="", in_reply_to="m1"))

    slug, arguments, _ = tools.calls[1]
    assert slug == "GMAIL_CREATE_EMAIL_DRAFT"
    assert arguments["thread_id"] == "t1"
    assert "subject" not in arguments
    assert resolved == ("ann@example.com", "bo@example.com")


async def test_outlook_new_and_reply():
    outbox, tools = _outbox()

    sent_new = await outbox.send(OUTLOOK, _mail())
    sent_reply = await outbox.send(OUTLOOK, _mail(to=(), subject="", in_reply_to="AAMk="))
    saved_new = await outbox.save_draft(OUTLOOK, _mail())
    saved_reply = await outbox.save_draft(OUTLOOK, _mail(to=(), subject="", in_reply_to="AAMk="))

    assert sent_new == ("ann@example.com", "bo@example.com")
    assert sent_reply is None
    assert saved_new == ("ann@example.com", "bo@example.com")
    assert saved_reply is None

    assert [slug for slug, _, _ in tools.calls] == [
        "OUTLOOK_SEND_EMAIL",
        "OUTLOOK_REPLY_EMAIL",
        "OUTLOOK_CREATE_DRAFT",
        "OUTLOOK_CREATE_DRAFT_REPLY",
    ]
    assert tools.calls[0][1]["to"] == "ann@example.com, bo@example.com"
    assert tools.calls[1][1] == {
        "message_id": "AAMk=",
        "comment": "Friday?",
        "cc_emails": ["cy@example.com"],
        "is_html": False,
    }
    assert tools.calls[2][1]["to_recipients"] == ["ann@example.com", "bo@example.com"]


_REQUEST = httpx.Request("POST", "https://backend.composio.dev/api/v3/tools/execute")


def _status_error(status: int, slug: str | None = None) -> composio_client.APIStatusError:
    body = {"error": {"slug": slug}} if slug else None
    response = httpx.Response(status, request=_REQUEST)
    return composio_client.APIStatusError("refused", response=response, body=body)


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        # The provider answered: whether reconnecting mends it.
        ({"successful": False, "data": {"status_code": 401}, "error": "x"}, MailAccessLost),
        (
            {"successful": False, "data": {"status_code": 403}, "error": "insufficient scopes"},
            MailAccessLost,
        ),
        (
            {"successful": False, "data": {"status_code": 403}, "error": "rateLimitExceeded"},
            MailUnavailable,
        ),
        ({"successful": False, "data": {}, "error": "invalid_grant"}, MailAccessLost),
        ({"successful": False, "data": {"status_code": 400}, "error": "x"}, MailUnavailable),
        # The provider failed with it, or its answer never came: maybe sent.
        ({"successful": False, "data": {"status_code": 500}, "error": "x"}, MailSendUnconfirmed),
        ({"successful": False, "data": {}, "error": "x"}, MailSendUnconfirmed),
        # Composio did not answer with a result.
        (composio_client.APITimeoutError(_REQUEST), MailSendUnconfirmed),
        (composio_client.APIConnectionError(request=_REQUEST), MailSendUnconfirmed),
        (_status_error(502), MailSendUnconfirmed),
        (_status_error(400), MailUnavailable),
        (_status_error(400, "ActionExecute_ConnectedAccountExpired"), MailAccessLost),
    ],
)
async def test_a_failure_says_whether_the_mail_may_be_out(
    answer: Any, failure: type[MailServiceError]
) -> None:
    outbox, _ = _outbox({"GMAIL_SEND_EMAIL": answer})

    with pytest.raises(MailServiceError) as raised:
        await outbox.send(GMAIL, _mail())

    assert type(raised.value) is failure


async def test_a_reply_whose_lookup_timed_out_was_not_sent():
    # Only the thread lookup was asked; nothing went out.
    outbox, tools = _outbox(
        {"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": composio_client.APITimeoutError(_REQUEST)}
    )

    with pytest.raises(MailUnavailable):
        await outbox.send(GMAIL, _mail(subject="", in_reply_to="m1"))

    assert [slug for slug, _, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]


async def test_an_attachment_is_uploaded_first_and_passed_by_reference(uploads):
    outbox, tools = _outbox()

    await outbox.send(GMAIL, _mail(attachments=(REPORT,)))

    (upload,) = uploads
    assert (upload.method, str(upload.url), upload.content) == (
        "PUT",
        "https://storage.test/report.pdf",
        b"%PDF-1",
    )
    # The URL is signed for the type it was asked with.
    assert upload.headers["content-type"] == "application/pdf"
    slug, arguments, _ = tools.calls[0]
    assert slug == "GMAIL_SEND_EMAIL"
    assert arguments["attachment"] == [
        {"name": "report.pdf", "mimetype": "application/pdf", "s3key": "req/report.pdf"}
    ]


@pytest.mark.parametrize(
    ("mailbox", "method", "reply", "slug"),
    [
        (GMAIL, "send", False, "GMAIL_SEND_EMAIL"),
        (GMAIL, "send", True, "GMAIL_REPLY_TO_THREAD"),
        (GMAIL, "save_draft", False, "GMAIL_CREATE_EMAIL_DRAFT"),
        (GMAIL, "save_draft", True, "GMAIL_CREATE_EMAIL_DRAFT"),
        (OUTLOOK, "send", False, "OUTLOOK_SEND_EMAIL"),
        (OUTLOOK, "send", True, "OUTLOOK_REPLY_EMAIL"),
        (OUTLOOK, "save_draft", False, "OUTLOOK_CREATE_DRAFT"),
    ],
)
async def test_every_message_that_takes_attachments_carries_them(
    uploads, mailbox, method, reply, slug
):
    outbox, tools = _outbox({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ORIGINAL})
    mail = _mail(attachments=(REPORT,))
    if reply:
        mail = _mail(to=(), subject="", in_reply_to="m1", attachments=(REPORT,))

    await getattr(outbox, method)(mailbox, mail)

    sent = [(called, arguments) for called, arguments, _ in tools.calls if called == slug]
    assert sent[0][1]["attachment"][0]["s3key"] == "req/report.pdf"


async def test_an_outlook_reply_draft_takes_no_attachments(uploads):
    # Its tool has no such argument: they would be dropped without a word.
    outbox, tools = _outbox()

    with pytest.raises(ValueError):
        await outbox.save_draft(
            OUTLOOK, _mail(to=(), subject="", in_reply_to="AAMk=", attachments=(REPORT,))
        )

    assert tools.calls == []
    assert uploads == []


async def test_an_upload_refused_sends_nothing(monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        composio_outbox.httpx,
        "AsyncClient",
        lambda **kwargs: real(
            transport=httpx.MockTransport(lambda request: httpx.Response(403)), **kwargs
        ),
    )
    outbox, tools = _outbox()

    with pytest.raises(MailUnavailable):
        await outbox.send(GMAIL, _mail(attachments=(REPORT,)))

    assert tools.calls == []


async def test_a_definition_composio_cannot_give_sends_nothing() -> None:
    # Before the call: nothing is out, so the draft stays retryable rather
    # than locked as maybe sent.
    outbox, tools = _outbox(definition=composio_client.APIConnectionError(request=_REQUEST))

    with pytest.raises(MailUnavailable):
        await outbox.send(GMAIL, _mail())

    assert tools.calls == []
