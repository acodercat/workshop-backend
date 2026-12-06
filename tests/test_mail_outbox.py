"""What :class:`ComposioMailOutbox` asks Composio for, per provider and kind of
message, and how it reads a failure — above all, whether the mail may have
gone out. The client is faked; the slugs and
arguments are the pinned toolkit versions' (``TOOLKIT_VERSIONS``)."""

from typing import Any

import composio_client
import httpx
import pytest

from app.integrations.mail.composio_outbox import ComposioMailOutbox
from app.integrations.mail.protocol import (
    MailAccessLost,
    Mailbox,
    MailOutboxError,
    MailOutboxUnavailable,
    MailProvider,
    MailSendUnconfirmed,
    OutgoingMail,
)

GMAIL = Mailbox(provider=MailProvider.GMAIL, account_id="ca_1", owner_id="u:7")
OUTLOOK = Mailbox(provider=MailProvider.OUTLOOK, account_id="ca_2", owner_id="u:7")


class FakeTools:
    def __init__(self, answers: dict[str, Any] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def execute(self, slug: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((slug, arguments, kwargs))
        answer = self.answers.get(slug, {"successful": True, "data": {}, "error": None})
        if isinstance(answer, Exception):
            raise answer
        return answer


def _outbox(answers: dict[str, Any] | None = None) -> tuple[ComposioMailOutbox, FakeTools]:
    tools = FakeTools(answers)
    client: Any = type("Client", (), {"tools": tools})()
    return ComposioMailOutbox(client), tools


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

    await outbox.send(GMAIL, _mail(to=(), subject="", in_reply_to="m1"))

    (fetch, fetch_args, _), (slug, arguments, _) = tools.calls
    assert (fetch, fetch_args["message_id"]) == ("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", "m1")
    assert slug == "GMAIL_REPLY_TO_THREAD"
    assert arguments["thread_id"] == "t1"
    # No one named: the original sender, as a bare address.
    assert arguments["recipient_email"] == "ann@example.com"


async def test_a_gmail_reply_draft_keeps_the_threads_subject():
    outbox, tools = _outbox({"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": _ORIGINAL})

    await outbox.save_draft(GMAIL, _mail(subject="", in_reply_to="m1"))

    slug, arguments, _ = tools.calls[1]
    assert slug == "GMAIL_CREATE_EMAIL_DRAFT"
    assert arguments["thread_id"] == "t1"
    assert "subject" not in arguments


async def test_outlook_new_and_reply():
    outbox, tools = _outbox()

    await outbox.send(OUTLOOK, _mail())
    await outbox.send(OUTLOOK, _mail(to=(), subject="", in_reply_to="AAMk="))
    await outbox.save_draft(OUTLOOK, _mail())
    await outbox.save_draft(OUTLOOK, _mail(to=(), subject="", in_reply_to="AAMk="))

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
            MailOutboxUnavailable,
        ),
        ({"successful": False, "data": {}, "error": "invalid_grant"}, MailAccessLost),
        ({"successful": False, "data": {"status_code": 400}, "error": "x"}, MailOutboxUnavailable),
        # The provider failed with it, or its answer never came: maybe sent.
        ({"successful": False, "data": {"status_code": 500}, "error": "x"}, MailSendUnconfirmed),
        ({"successful": False, "data": {}, "error": "x"}, MailSendUnconfirmed),
        # Composio did not answer with a result.
        (composio_client.APITimeoutError(_REQUEST), MailSendUnconfirmed),
        (composio_client.APIConnectionError(request=_REQUEST), MailSendUnconfirmed),
        (_status_error(502), MailSendUnconfirmed),
        (_status_error(400), MailOutboxUnavailable),
        (_status_error(400, "ActionExecute_ConnectedAccountExpired"), MailAccessLost),
    ],
)
async def test_a_failure_says_whether_the_mail_may_be_out(
    answer: Any, failure: type[MailOutboxError]
) -> None:
    outbox, _ = _outbox({"GMAIL_SEND_EMAIL": answer})

    with pytest.raises(MailOutboxError) as raised:
        await outbox.send(GMAIL, _mail())

    assert type(raised.value) is failure


async def test_a_reply_whose_lookup_timed_out_was_not_sent():
    # Only the thread lookup was asked; nothing went out.
    outbox, tools = _outbox(
        {"GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID": composio_client.APITimeoutError(_REQUEST)}
    )

    with pytest.raises(MailOutboxUnavailable):
        await outbox.send(GMAIL, _mail(subject="", in_reply_to="m1"))

    assert [slug for slug, _, _ in tools.calls] == ["GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"]
