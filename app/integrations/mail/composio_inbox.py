"""Listing and reading a mailbox through Composio's Gmail and Outlook tools.

Each provider answers in its own shape, and :func:`gmail_summary` /
:func:`outlook_summary` (and the ``_message`` pair) read them:

- Gmail's tools flatten a message into one record — ``messageId``,
  ``sender`` and ``to`` (``Name <address>`` lines), ``subject``,
  ``messageTimestamp`` (ISO 8601), ``labelIds`` (``UNREAD`` while unread),
  ``preview.body``, ``messageText`` (the plain-text body) and
  ``attachmentList``. A read also carries Gmail's ``payload``, whose
  ``headers`` are the only place the Cc line is. A folder is a search
  (``in:inbox``), paged by Gmail's ``nextPageToken``.
- Outlook's tools pass Microsoft Graph's ``message`` resource through:
  ``id``, ``subject``, ``from`` / ``toRecipients`` / ``ccRecipients``
  (``emailAddress`` each), ``receivedDateTime``, ``isRead``, ``bodyPreview``,
  ``hasAttachments`` and ``body``. A folder is listed by its well-known name
  and searched within, paged by the tool's ``next_page_token``.

The worker reads the same records for the agent
(``agent_worker/infra/mail/``); the two are separate because the page and
the agent want different things of a message.

Nothing is retried, and nothing is written: listing and reading leave a
message unread.
"""

from collections.abc import Mapping
from datetime import datetime
from email.utils import getaddresses, parseaddr
from typing import Any

import composio_client
from composio import Composio

from app.integrations.composio.client import LOST_CONNECTION_SLUGS, call_composio, refusal_slug
from app.integrations.mail.composio import grant_refused, provider_status
from app.integrations.mail.html_text import readable
from app.integrations.mail.protocol import (
    MailAccessLost,
    Mailbox,
    MailContact,
    MailFolder,
    MailMessage,
    MailMessageNotFound,
    MailPage,
    MailProvider,
    MailServiceError,
    MailSummary,
    MailUnavailable,
)

_GMAIL_LIST = "GMAIL_FETCH_EMAILS"
_GMAIL_READ = "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"
_GMAIL_FOLDERS = {MailFolder.INBOX: "in:inbox", MailFolder.SENT: "in:sent"}

_OUTLOOK_LIST = "OUTLOOK_LIST_MESSAGES"
_OUTLOOK_READ = "OUTLOOK_GET_MESSAGE"
_OUTLOOK_FOLDERS = {MailFolder.INBOX: "inbox", MailFolder.SENT: "sentitems"}
_OUTLOOK_LISTED = [
    *("id", "subject", "from", "toRecipients", "receivedDateTime"),
    *("isRead", "bodyPreview", "hasAttachments"),
]


class ComposioMailInbox:
    """:class:`~app.integrations.mail.protocol.MailInbox` over Composio, on
    the client pinned at :data:`~app.integrations.mail.composio.TOOLKIT_VERSIONS`
    (the versions these slugs and records are spelled at)."""

    def __init__(self, client: Composio) -> None:
        self._client = client

    async def list_messages(
        self,
        mailbox: Mailbox,
        folder: MailFolder,
        *,
        query: str,
        cursor: str | None,
        limit: int,
    ) -> MailPage:
        arguments: dict[str, Any]
        match mailbox.provider:
            case MailProvider.GMAIL:
                arguments = {
                    "query": f"{_GMAIL_FOLDERS[folder]} {query}".strip(),
                    "max_results": limit,
                    # The preview needs the detailed fetch; the payload
                    # (each whole message) is not wanted.
                    "verbose": True,
                    "include_payload": False,
                }
                if cursor:
                    arguments["page_token"] = cursor
                data = await self._run(mailbox, _GMAIL_LIST, arguments)
                records = _records(data, "messages")
                return MailPage(
                    items=tuple(gmail_summary(record) for record in records),
                    next_cursor=_text(data.get("nextPageToken")) or None,
                )
            case MailProvider.OUTLOOK:
                arguments = {
                    "folder": _OUTLOOK_FOLDERS[folder],
                    "top": limit,
                    "select": _OUTLOOK_LISTED,
                }
                if query:
                    # Graph returns a search newest first, unsorted.
                    arguments["search"] = query
                if cursor:
                    arguments["page_token"] = cursor
                data = await self._run(mailbox, _OUTLOOK_LIST, arguments)
                resources = _records(data, "value")
                return MailPage(
                    items=tuple(outlook_summary(resource) for resource in resources),
                    next_cursor=_text(data.get("next_page_token")) or None,
                )

    async def read_message(self, mailbox: Mailbox, message_id: str) -> MailMessage:
        match mailbox.provider:
            case MailProvider.GMAIL:
                record = await self._run(
                    mailbox,
                    _GMAIL_READ,
                    {"message_id": message_id, "format": "full"},
                    reading=True,
                )
                return gmail_message(record)
            case MailProvider.OUTLOOK:
                resource = await self._run(
                    mailbox, _OUTLOOK_READ, {"message_id": message_id}, reading=True
                )
                return outlook_message(resource)

    async def _run(
        self,
        mailbox: Mailbox,
        slug: str,
        arguments: dict[str, Any],
        *,
        reading: bool = False,
    ) -> dict[str, Any]:
        """``slug``'s ``data``, run as the mailbox's owner on its grant.
        ``reading`` is whether it reads one message by id — the only call a
        missing message can fail."""
        result = await call_composio(
            lambda: self._client.tools.execute(
                slug,
                arguments,
                connected_account_id=mailbox.account_id,
                user_id=mailbox.owner_id,
            ),
            lambda error: _call_failure(slug, error),
        )
        if not result.get("successful"):
            raise _provider_failure(slug, result, reading=reading)
        data = result.get("data")
        if not isinstance(data, dict):
            raise MailUnavailable(f"{slug}: no data in the answer")
        return data


def gmail_summary(record: dict[str, Any]) -> MailSummary:
    """One Gmail record as a listed message."""
    preview = record.get("preview")
    labels = record.get("labelIds")
    return MailSummary(
        id=_text(record.get("messageId")),
        sender=_contact(_text(record.get("sender"))),
        recipients=_contacts(_text(record.get("to"))),
        subject=_text(record.get("subject")),
        snippet=_text(preview.get("body") if isinstance(preview, dict) else None).strip(),
        received_at=_time(record.get("messageTimestamp")),
        unread=isinstance(labels, list) and "UNREAD" in labels,
        has_attachments=bool(_list(record.get("attachmentList"))),
    )


def gmail_message(record: dict[str, Any]) -> MailMessage:
    """One Gmail record read in full."""
    payload = record.get("payload")
    headers = payload.get("headers") if isinstance(payload, dict) else None
    cc = next(
        (
            _text(header.get("value"))
            for header in _list(headers)
            if isinstance(header, dict) and _text(header.get("name")).lower() == "cc"
        ),
        "",
    )
    return MailMessage(
        summary=gmail_summary(record),
        cc=_contacts(cc),
        body=readable(_text(record.get("messageText"))),
    )


def outlook_summary(resource: dict[str, Any]) -> MailSummary:
    """One Graph ``message`` as a listed message."""
    return MailSummary(
        id=_text(resource.get("id")),
        sender=_recipient(resource.get("from")),
        recipients=_recipients(resource.get("toRecipients")),
        subject=_text(resource.get("subject")),
        snippet=_text(resource.get("bodyPreview")).strip(),
        received_at=_time(resource.get("receivedDateTime")),
        unread=resource.get("isRead") is False,
        has_attachments=resource.get("hasAttachments") is True,
    )


def outlook_message(resource: dict[str, Any]) -> MailMessage:
    """One Graph ``message`` read in full."""
    body = resource.get("body")
    return MailMessage(
        summary=outlook_summary(resource),
        cc=_recipients(resource.get("ccRecipients")),
        body=readable(_text(body.get("content") if isinstance(body, dict) else None)),
    )


def _call_failure(slug: str, error: Exception) -> MailServiceError:
    """Composio answered with an error, not a result: a refusal for the
    connected account is the grant's; anything else, unavailability."""
    refusal = refusal_slug(error) if isinstance(error, composio_client.ComposioError) else None
    detail = f"{slug}: {type(error).__name__} {refusal or ''}".rstrip()
    if refusal in LOST_CONNECTION_SLUGS:
        return MailAccessLost(detail)
    return MailUnavailable(detail)


def _provider_failure(slug: str, result: Mapping[str, Any], *, reading: bool) -> MailServiceError:
    """The tool ran and did not succeed. Gmail answers an id that is not one
    of its ids with 400, and Graph a malformed one likewise; to the page,
    both name no message, as a 404 does."""
    status = provider_status(result)
    detail = f"{slug}: provider HTTP {status}"
    if grant_refused(result):
        return MailAccessLost(detail)
    if reading and status in (400, 404):
        return MailMessageNotFound(detail)
    return MailUnavailable(detail)


def _records(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The listing under ``key``; a listing without one is no answer."""
    records = data.get(key)
    if not isinstance(records, list):
        raise MailUnavailable(f"no {key} in the answer")
    return [record for record in records if isinstance(record, dict)]


def _contact(line: str) -> MailContact | None:
    """``Name <address>`` as a contact, or None for an empty line."""
    name, address = parseaddr(line)
    return MailContact(name=name, address=address) if name or address else None


def _contacts(line: str) -> tuple[MailContact, ...]:
    """A comma-separated address line as contacts."""
    return tuple(
        MailContact(name=name, address=address)
        for name, address in getaddresses([line])
        if name or address
    )


def _recipient(value: Any) -> MailContact | None:
    """A Graph ``recipient`` as a contact."""
    email = value.get("emailAddress") if isinstance(value, dict) else None
    if not isinstance(email, dict):
        return None
    name, address = _text(email.get("name")), _text(email.get("address"))
    return MailContact(name=name, address=address) if name or address else None


def _recipients(value: Any) -> tuple[MailContact, ...]:
    return tuple(contact for item in _list(value) if (contact := _recipient(item)))


def _time(value: Any) -> datetime | None:
    """An ISO 8601 timestamp, or None for anything else."""
    try:
        return datetime.fromisoformat(_text(value))
    except ValueError:
        return None


# Composio passes each provider's records on as it received them, so any
# field may be missing or of another type: a listing keeps what is there
# rather than failing over one odd field.


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
