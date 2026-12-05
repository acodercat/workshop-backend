"""Emails the agent drafted, and the user's click that sends or saves one.

The agent has no tool that sends mail. Its ``email_draft`` call only proposes
a message, which the conversation shows as a card; the mail the agent reads
is anyone's to write, and an agent that could send on its own could be told
to by an email. Sending is :func:`act_on_draft`, reached only from the
user's own click in the browser.

What the user approved is the request's, not the agent's: the card lets them
edit the message, and what they saw is what goes out. The draft is still
looked up in the session's messages — it must be a call the agent made here
and that was not refused — for its mailbox (the provider it named, switched
on in this session) and, for a reply, the message it answers.

A draft goes out at most once (:class:`~app.models.mail_draft.MailDraft`):
the click is claimed in a committed row before the provider is asked, a
failure releases the claim for a retry, and a claim whose outcome never
arrived is kept — sending it again could send it twice.

The agent learns what became of its draft on the user's next message
(:func:`report_handled`), so it neither asks whether to send it nor
believes it unsent.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    MailAccessLostError,
    MailAccountNotFoundError,
    MailDraftAlreadyHandledError,
    MailDraftInvalidError,
    MailDraftNotFoundError,
    MailProviderUnavailableError,
)
from app.integrations.mail.protocol import Mailbox, MailDeliveryError, MailProvider, OutgoingMail
from app.models.mail_account import MailAccount
from app.models.mail_draft import MailDraft, MailDraftAction, MailDraftStatus
from app.models.message import Message, MessageRole
from app.models.session_mail_account import SessionMailAccount
from app.schemas.mail import MailDraftCreate
from app.services.mail.deployment import mail_outbox

# The worker's tool, and the provider names its ``provider`` argument takes.
EMAIL_DRAFT_TOOL = "email_draft"
_PROVIDERS: Mapping[str, MailProvider] = {
    "gmail": MailProvider.GMAIL,
    "outlook": MailProvider.OUTLOOK,
}
_PROVIDER_NAMES: Mapping[MailProvider, str] = {
    MailProvider.GMAIL: "Gmail",
    MailProvider.OUTLOOK: "Outlook",
}
_ONE_CLICK_PER_DRAFT = "uq_mail_draft_session_id_tool_use_id"
# How much of an edited text the agent is told, at most.
_REPORTED_BODY_CHARS = 2_000


@dataclass(frozen=True)
class ProposedDraft:
    """An ``email_draft`` call as the agent made it."""

    provider: MailProvider
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    # The provider's id of the message this answers; None for a new one.
    reply_to: str | None


def proposed_draft(blocks: Sequence[Mapping[str, Any]], tool_use_id: str) -> ProposedDraft | None:
    """The draft ``tool_use_id`` proposed in a message's blocks, or None:
    no such ``email_draft`` call, one the worker refused (its result is an
    error), or one whose arguments no longer read as a draft.

    The arguments are the model's own, as the worker stored them before
    validating: addresses are trimmed here as the worker trimmed them."""
    args: Mapping[str, Any] | None = None
    succeeded = False
    for block in blocks:
        if block.get("tool_use_id") != tool_use_id:
            continue
        if block.get("type") == "tool_use" and block.get("tool") == EMAIL_DRAFT_TOOL:
            raw = block.get("args")
            args = raw if isinstance(raw, Mapping) else None
        elif block.get("type") == "tool_result" and not block.get("is_error"):
            succeeded = True
    if args is None or not succeeded:
        return None
    provider = _PROVIDERS.get(str(args.get("provider")))
    body = args.get("body")
    reply_to = args.get("reply_to")
    if provider is None or not isinstance(body, str):
        return None
    return ProposedDraft(
        provider=provider,
        to=_addresses(args.get("to")),
        cc=_addresses(args.get("cc")),
        subject=str(args.get("subject") or ""),
        body=body,
        reply_to=reply_to if isinstance(reply_to, str) and reply_to else None,
    )


async def list_drafts(db: AsyncSession, session_id: uuid.UUID) -> list[MailDraft]:
    """What the user did with the session's drafts, oldest first."""
    rows = await db.execute(
        select(MailDraft).where(MailDraft.session_id == session_id).order_by(MailDraft.id)
    )
    return list(rows.scalars())


async def act_on_draft(
    db: AsyncSession,
    user_id: int,
    session_id: uuid.UUID,
    tool_use_id: str,
    approved: MailDraftCreate,
) -> MailDraft:
    """Send the draft ``tool_use_id`` as the user ``approved`` it, or save it
    to their mailbox's drafts. The caller has checked the session is theirs.

    Commits, twice: the claim must be durable before the provider is asked,
    so that a second click finds it however the first one ends.

    Raises:
        MailDraftNotFoundError: no draft by that call in this session.
        MailAccountNotFoundError: the draft's mailbox is not switched on here.
        MailDraftInvalidError: a new message names no recipient.
        MailDraftAlreadyHandledError: it was sent or saved already.
        MailAccessLostError: the grant no longer allows it.
        MailProviderUnavailableError: the provider could not be reached.
    """
    proposed = await _proposed_in_session(db, session_id, tool_use_id)
    mailbox = await _session_mailbox(db, user_id, session_id, proposed.provider)
    # A reply has the original sender to go to; a new message has no one.
    # To, specifically: Outlook will not send a message that has only Cc.
    if proposed.reply_to is None and not approved.to:
        raise MailDraftInvalidError("A new message needs a recipient")
    outbox = mail_outbox()
    if outbox is None:
        raise MailProviderUnavailableError("Mail cannot be sent here")

    draft = MailDraft(
        session_id=session_id,
        tool_use_id=tool_use_id,
        provider=proposed.provider,
        action=approved.action,
        status=MailDraftStatus.PENDING,
        to=list(approved.to),
        cc=list(approved.cc),
        subject=approved.subject,
        body=approved.body,
        edited=_edited(proposed, approved),
    )
    db.add(draft)
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        if _ONE_CLICK_PER_DRAFT not in str(error.orig):
            raise
        raise MailDraftAlreadyHandledError("This draft has already been handled") from None

    mail = OutgoingMail(
        to=tuple(approved.to),
        cc=tuple(approved.cc),
        subject=approved.subject,
        body=approved.body,
        reply_to=proposed.reply_to,
    )
    try:
        if approved.action is MailDraftAction.SEND:
            await outbox.send(mailbox, mail)
        else:
            await outbox.save_draft(mailbox, mail)
    except MailDeliveryError as error:
        # Nothing went out: release the claim, so the user can try again.
        await db.delete(draft)
        await db.commit()
        if error.access_lost:
            raise MailAccessLostError(str(error)) from error
        raise MailProviderUnavailableError(str(error)) from error

    draft.status = MailDraftStatus.DONE
    draft.completed_at = datetime.now(UTC)
    await db.commit()
    return draft


async def report_handled(db: AsyncSession, session_id: uuid.UUID) -> list[str]:
    """What the agent is told of the session's drafts the user has sent or
    saved since it was last told: one reminder each, for the turn being
    enqueued. Marks them told. Does not commit — in the enqueue's
    transaction, so a turn that is not enqueued tells nothing."""
    drafts = list(
        (
            await db.execute(
                select(MailDraft)
                .where(
                    MailDraft.session_id == session_id,
                    MailDraft.status == MailDraftStatus.DONE,
                    MailDraft.reported_at.is_(None),
                )
                .order_by(MailDraft.id)
                .with_for_update()
            )
        ).scalars()
    )
    now = datetime.now(UTC)
    for draft in drafts:
        draft.reported_at = now
    return [_report(draft) for draft in drafts]


def _report(draft: MailDraft) -> str:
    """The reminder for one handled draft. The text quoted is the user's
    own, as they approved it."""
    name = _PROVIDER_NAMES[draft.provider]
    done = (
        f"sent it from {name}"
        if draft.action is MailDraftAction.SEND
        else f"saved it to their {name} drafts, unsent"
    )
    how = "after editing it" if draft.edited else "as you wrote it"
    lines = [
        f"The user {done}, {how} — the email you drafted in call {draft.tool_use_id}.",
        f"To: {', '.join(draft.to) or 'the original sender'}",
    ]
    if draft.cc:
        lines.append(f"Cc: {', '.join(draft.cc)}")
    if draft.edited:
        lines.append(f"Subject: {draft.subject}")
        body = draft.body
        if len(body) > _REPORTED_BODY_CHARS:
            body = body[:_REPORTED_BODY_CHARS].rstrip() + "…"
        lines.append(f"Text as approved:\n{body}")
    return "\n".join(lines)


async def _proposed_in_session(
    db: AsyncSession, session_id: uuid.UUID, tool_use_id: str
) -> ProposedDraft:
    rows = await db.execute(
        select(Message.blocks).where(
            Message.session_id == session_id,
            Message.role == MessageRole.ASSISTANT,
            Message.blocks.contains([{"type": "tool_use", "tool_use_id": tool_use_id}]),
        )
    )
    for blocks in rows.scalars():
        proposed = proposed_draft(blocks, tool_use_id)
        if proposed is not None:
            return proposed
    raise MailDraftNotFoundError(f"No email draft {tool_use_id} in this session")


async def _session_mailbox(
    db: AsyncSession, user_id: int, session_id: uuid.UUID, provider: MailProvider
) -> Mailbox:
    """The user's mailbox on ``provider``, if this session has it switched
    on — the same rule as what a turn may read."""
    account = await db.scalar(
        select(MailAccount)
        .join(SessionMailAccount, SessionMailAccount.mail_account_id == MailAccount.id)
        .where(
            SessionMailAccount.session_id == session_id,
            MailAccount.user_id == user_id,
            MailAccount.provider == provider,
        )
    )
    if account is None:
        raise MailAccountNotFoundError(f"No {provider} mailbox is on in this session")
    return Mailbox(
        provider=account.provider,
        grant_id=account.external_account_id,
        owner_id=account.external_user_id,
    )


def _edited(proposed: ProposedDraft, approved: MailDraftCreate) -> bool:
    """Whether the user changed the draft. Addresses compare without regard
    to case — mail services ignore it, and so does the card's own check, so
    the agent is never told of an edit the card did not show."""
    return (
        _folded(approved.to) != _folded(proposed.to)
        or _folded(approved.cc) != _folded(proposed.cc)
        or approved.subject != proposed.subject
        or approved.body != proposed.body
    )


def _folded(addresses: Sequence[str]) -> tuple[str, ...]:
    return tuple(address.lower() for address in addresses)


def _addresses(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(address.strip() for address in value if isinstance(address, str))
