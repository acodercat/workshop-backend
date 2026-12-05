"""Sending mail, and saving drafts, through Composio's Gmail and Outlook tools.

Only the backend sends, and only on the user's click: the agent proposes a
draft and has no tool that sends (see :mod:`app.services.mail.drafts`).

Each provider spells a message differently, and a reply differently again:

- Gmail answers within a *thread*, which Composio's tools name by thread id,
  not by the message id the agent read. The thread is looked up here from
  the message — never taken from the client — along with its sender, the
  recipient when the user named none. A reply's subject is the thread's.
- Outlook answers a message by its id, to its sender; its reply tools take
  no recipient or subject at all.

Bodies are sent as plain text. Nothing is retried: a call that failed after
the provider accepted it must not send the message twice.
"""

import asyncio
from collections.abc import Callable
from email.utils import parseaddr
from typing import Any

import composio_client
from composio import Composio
from composio.exceptions import ComposioError

from app.integrations.mail.protocol import (
    Mailbox,
    MailDeliveryError,
    MailProvider,
    OutgoingMail,
)

# Composio's refusals for a connection that no longer serves the user:
# gone (revoked, deleted), not theirs, or lapsed.
_LOST_CONNECTION_SLUGS = frozenset(
    {
        "ActionExecute_ConnectedAccountNotFound",
        "ActionExecute_ConnectedAccountEntityIdMismatch",
        "ActionExecute_ConnectedAccountInactive",
        "ActionExecute_ConnectedAccountExpired",
    }
)


class ComposioMailOutbox:
    """:class:`~app.integrations.mail.protocol.MailOutbox` over Composio, on
    the client :func:`~app.integrations.mail.composio.pinned_composio` made
    (its pinned toolkit versions are the ones these slugs are spelled at)."""

    def __init__(self, client: Composio) -> None:
        self._client = client

    async def send(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        match mailbox.provider:
            case MailProvider.GMAIL:
                if mail.reply_to is None:
                    await self._run(mailbox, "GMAIL_SEND_EMAIL", _gmail_message(mail, mail.to))
                    return
                thread_id, recipients = await self._gmail_reply(mailbox, mail.reply_to, mail.to)
                await self._run(
                    mailbox,
                    "GMAIL_REPLY_TO_THREAD",
                    {
                        "thread_id": thread_id,
                        "message_body": mail.body,
                        "is_html": False,
                        **_gmail_recipients(recipients, mail.cc),
                    },
                )
            case MailProvider.OUTLOOK:
                if mail.reply_to is None:
                    await self._run(
                        mailbox,
                        "OUTLOOK_SEND_EMAIL",
                        {
                            # One string, comma-separated: the tool's spelling.
                            "to": ", ".join(mail.to),
                            "cc_emails": list(mail.cc),
                            "subject": mail.subject,
                            "body": mail.body,
                            "is_html": False,
                            "save_to_sent_items": True,
                        },
                    )
                    return
                await self._run(
                    mailbox,
                    "OUTLOOK_REPLY_EMAIL",
                    {
                        "message_id": mail.reply_to,
                        "comment": mail.body,
                        "cc_emails": list(mail.cc),
                        "is_html": False,
                    },
                )

    async def save_draft(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        match mailbox.provider:
            case MailProvider.GMAIL:
                if mail.reply_to is None:
                    await self._run(
                        mailbox, "GMAIL_CREATE_EMAIL_DRAFT", _gmail_message(mail, mail.to)
                    )
                    return
                thread_id, recipients = await self._gmail_reply(mailbox, mail.reply_to, mail.to)
                # No subject: one would start a new thread instead.
                await self._run(
                    mailbox,
                    "GMAIL_CREATE_EMAIL_DRAFT",
                    {
                        "thread_id": thread_id,
                        "body": mail.body,
                        "is_html": False,
                        **_gmail_recipients(recipients, mail.cc),
                    },
                )
            case MailProvider.OUTLOOK:
                if mail.reply_to is None:
                    await self._run(
                        mailbox,
                        "OUTLOOK_CREATE_DRAFT",
                        {
                            "to_recipients": list(mail.to),
                            "cc_recipients": list(mail.cc),
                            "subject": mail.subject,
                            "body": mail.body,
                            "is_html": False,
                        },
                    )
                    return
                await self._run(
                    mailbox,
                    "OUTLOOK_CREATE_DRAFT_REPLY",
                    {"message_id": mail.reply_to, "comment": mail.body, "cc_emails": list(mail.cc)},
                )

    async def _gmail_reply(
        self, mailbox: Mailbox, reply_to: str, to: tuple[str, ...]
    ) -> tuple[str, tuple[str, ...]]:
        """The thread of message ``reply_to``, and who an answer to it goes
        to: ``to``, or the original sender when the user named no one."""
        original = await self._run(
            mailbox,
            "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
            {"message_id": reply_to, "format": "metadata"},
        )
        thread_id = original.get("threadId") if isinstance(original, dict) else None
        if not isinstance(thread_id, str) or not thread_id:
            raise MailDeliveryError("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID: no thread in the answer")
        if to:
            return thread_id, to
        sender = parseaddr(str(original.get("sender") or ""))[1]
        if not sender:
            raise MailDeliveryError("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID: no sender to answer")
        return thread_id, (sender,)

    async def _run(self, mailbox: Mailbox, slug: str, arguments: dict[str, Any]) -> Any:
        """``slug``'s ``data``, run as the mailbox's owner on its grant."""
        result = await self._call(
            slug,
            lambda: self._client.tools.execute(
                slug,
                arguments,
                connected_account_id=mailbox.grant_id,
                user_id=mailbox.owner_id,
            ),
        )
        if not result.get("successful"):
            raise _provider_failure(slug, result)
        return result.get("data")

    async def _call(self, slug: str, call: Callable[[], Any]) -> Any:
        try:
            return await asyncio.to_thread(call)
        # The SDK's own errors, and those of the HTTP client it wraps: the
        # tool was not run.
        except (ComposioError, composio_client.ComposioError) as error:
            refusal = _refusal_slug(error)
            raise MailDeliveryError(
                f"{slug}: {type(error).__name__} {refusal or ''}".rstrip(),
                access_lost=refusal in _LOST_CONNECTION_SLUGS,
            ) from error


def _gmail_message(mail: OutgoingMail, recipients: tuple[str, ...]) -> dict[str, Any]:
    return {
        "subject": mail.subject,
        "body": mail.body,
        "is_html": False,
        **_gmail_recipients(recipients, mail.cc),
    }


def _gmail_recipients(to: tuple[str, ...], cc: tuple[str, ...]) -> dict[str, Any]:
    """Gmail's tools take the first recipient and the rest apart."""
    recipients: dict[str, Any] = {"cc": list(cc)}
    if to:
        recipients["recipient_email"] = to[0]
        recipients["extra_recipients"] = list(to[1:])
    return recipients


def _provider_failure(slug: str, result: Any) -> MailDeliveryError:
    """The tool ran and the provider refused. Composio puts the provider's
    HTTP status in ``data.status_code``; with none, the provider was never
    reached — Composio could not refresh the grant's token, which OAuth's
    ``invalid_grant`` says the user revoked. The provider's error text is
    not kept: it can quote the message and the mailbox."""
    data = result.get("data")
    status = data.get("status_code") if isinstance(data, dict) else None
    error = str(result.get("error") or "")
    access_lost = status in (401, 403) or (status is None and "invalid_grant" in error)
    return MailDeliveryError(f"{slug}: provider HTTP {status}", access_lost=access_lost)


def _refusal_slug(error: Exception) -> str | None:
    """Composio's slug for why it would not run a tool, from the error body
    the HTTP client kept; None for an error without one."""
    body = getattr(error, "body", None)
    detail = body.get("error") if isinstance(body, dict) else None
    slug = detail.get("slug") if isinstance(detail, dict) else None
    return slug if isinstance(slug, str) else None
