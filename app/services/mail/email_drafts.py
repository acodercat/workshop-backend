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
on in this session), for a reply the message it answers, and for its
attachments: the files the worker stored on the call's result. The user can
drop an attachment, never add one, so a request names none but the draft's.

A draft goes out at most once
(:class:`~app.models.email_draft_outcome.EmailDraftOutcome`): the click is
claimed in a committed row before the provider is asked, a failure that
sent nothing releases the claim for a retry, and a claim whose outcome
never arrived is kept — sending it again could send it twice.

The agent learns what became of its draft on the user's next message
(:func:`report_outcomes`), so it neither asks whether to send it nor
believes it unsent.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.pagination import paginate
from app.database import release_connection, violated_constraint
from app.errors import (
    EmailAttachmentUnavailableError,
    EmailDraftAlreadyHandledError,
    EmailDraftInvalidError,
    EmailDraftMailboxOffError,
    EmailDraftNotFoundError,
    EmailSendUnconfirmedError,
    MailAccessLostError,
    MailProviderUnavailableError,
)
from app.integrations.mail.protocol import (
    MailAccessLost,
    MailAttachment,
    Mailbox,
    MailProvider,
    MailSendUnconfirmed,
    MailServiceError,
    OutgoingMail,
    saves_with_attachments,
)
from app.models.email_draft_outcome import (
    EmailDraftAction,
    EmailDraftOutcome,
    EmailDraftOutcomeStatus,
)
from app.models.mail_account import MailAccount
from app.models.message import Message, MessageRole
from app.models.session import Session
from app.models.session_mail_account import SessionMailAccount
from app.schemas.mail import MAIL_ADDRESS_PATTERN, EmailDraftDecision
from app.services import file_storage
from app.services.mail import accounts
from app.services.mail.deployment import mail_outbox

logger = logging.getLogger(__name__)

# The worker's tool, and the provider names its ``provider`` argument takes.
_EMAIL_DRAFT_TOOL = "email_draft"
_MAIL_READ_TOOLS = frozenset({"email_read", "email_search"})
_MAIL_ADDRESS_RE = re.compile(MAIL_ADDRESS_PATTERN)
_OPEN_EMAIL_CONTENT = re.compile(r'<email_content message_id="([A-Za-z0-9_=-]{1,512})">\n')
_CLOSE_EMAIL_CONTENT = "\n</email_content>"
_PROVIDERS: Mapping[str, MailProvider] = {
    "gmail": MailProvider.GMAIL,
    "outlook": MailProvider.OUTLOOK,
}
_PROVIDER_NAMES: Mapping[MailProvider, str] = {
    MailProvider.GMAIL: "Gmail",
    MailProvider.OUTLOOK: "Outlook",
}
_ONE_CLICK_PER_DRAFT = "uq_email_draft_outcome_session_id_tool_use_id"
# How long a claim may wait on the provider before it counts as unconfirmed
# — told to the agent, listed on the Mail page: far past any request's
# timeout, so a send still in flight is never called lost.
_UNCONFIRMED_AFTER = timedelta(minutes=5)


@dataclass(frozen=True)
class DraftAttachment:
    """A file the agent attached, as the worker stored it: uploaded from the
    sandbox when the call ran."""

    file_key: str
    filename: str
    mime_type: str


@dataclass(frozen=True)
class EmailDraft:
    """An ``email_draft`` call as the agent made it."""

    provider: MailProvider
    to: tuple[str, ...]
    cc: tuple[str, ...]
    subject: str
    body: str
    # The provider's id of the message this answers; None for a new one.
    in_reply_to: str | None
    attachments: tuple[DraftAttachment, ...]


def email_draft(blocks: Sequence[Mapping[str, Any]], tool_use_id: str) -> EmailDraft | None:
    """The draft ``tool_use_id`` proposed in a message's blocks, or None:
    no such ``email_draft`` call, one the worker refused (its result is an
    error), or one whose arguments no longer read as a draft.

    The arguments are the model's own, as the worker stored them before
    validating: addresses are trimmed here as the worker trimmed them. The
    attachments are the result's files — what the worker uploaded, not the
    sandbox paths the model named."""
    args: Mapping[str, Any] | None = None
    result: Mapping[str, Any] | None = None
    for block in blocks:
        if block.get("tool_use_id") != tool_use_id:
            continue
        if block.get("type") == "tool_use" and block.get("tool") == _EMAIL_DRAFT_TOOL:
            raw = block.get("args")
            args = raw if isinstance(raw, Mapping) else None
        elif block.get("type") == "tool_result" and not block.get("is_error"):
            result = block
    if args is None or result is None:
        return None
    provider = _PROVIDERS.get(str(args.get("provider")))
    body = args.get("body")
    reply_to = args.get("reply_to")
    if provider is None or not isinstance(body, str):
        return None
    return EmailDraft(
        provider=provider,
        to=_addresses(args.get("to")),
        cc=_addresses(args.get("cc")),
        subject=str(args.get("subject") or ""),
        body=body,
        in_reply_to=reply_to if isinstance(reply_to, str) and reply_to else None,
        attachments=_draft_attachments(result.get("files")),
    )


def extract_email_content_senders(output: str) -> dict[str, str]:
    """Extract ``{message_id: bare_sender_address}`` from an ``email_read`` or
    ``email_search`` result.

    Walks only top-level ``<email_content message_id="...">`` blocks and reads
    only the header lines before the first blank line, stopping at the first
    ``From: `` header so text inside an email body or snippet cannot forge a
    sender address.
    """
    normalized = output.replace("\r\n", "\n")
    senders: dict[str, str] = {}
    pos = 0
    length = len(normalized)
    while pos < length:
        while pos < length and normalized[pos] in " \t\n":
            pos += 1
        if pos >= length:
            break
        match = _OPEN_EMAIL_CONTENT.match(normalized, pos)
        if match is None:
            break
        message_id = match.group(1)
        body_start = match.end()
        close_at = normalized.find(_CLOSE_EMAIL_CONTENT, body_start)
        if close_at == -1:
            break
        sender = _sender_from_headers(normalized[body_start:close_at])
        if sender is not None:
            senders[message_id] = sender
        pos = close_at + len(_CLOSE_EMAIL_CONTENT)
    return senders


def reply_senders_from_blocks(blocks: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Extract ``{message_id: sender_address}`` from every succeeded
    ``email_read`` / ``email_search`` call in one message's blocks."""
    mail_read_calls: set[str] = set()
    senders: dict[str, str] = {}
    for block in blocks:
        block_type = block.get("type")
        tool_use_id = block.get("tool_use_id")
        if not isinstance(tool_use_id, str):
            continue
        if block_type == "tool_use" and block.get("tool") in _MAIL_READ_TOOLS:
            mail_read_calls.add(tool_use_id)
        elif (
            block_type == "tool_result"
            and not block.get("is_error")
            and (tool_use_id in mail_read_calls or block.get("tool") in _MAIL_READ_TOOLS)
        ):
            output = block.get("output")
            if isinstance(output, str) and output:
                senders.update(extract_email_content_senders(output))
    return senders


def reply_senders_from_messages(
    message_blocks: Iterable[Sequence[Mapping[str, Any]]],
) -> dict[str, str]:
    """Merge :func:`reply_senders_from_blocks` across assistant messages in order."""
    senders: dict[str, str] = {}
    for blocks in message_blocks:
        senders.update(reply_senders_from_blocks(blocks))
    return senders


async def list_reply_senders(
    db: AsyncSession,
    session_id: uuid.UUID,
    *,
    before_message_id: int | None = None,
) -> dict[str, str]:
    """Original sender addresses seen by ``email_read`` / ``email_search``
    across ``session_id``'s assistant messages (or those older than
    ``before_message_id`` when paginating)."""
    stmt = (
        select(Message.blocks)
        .where(
            Message.session_id == session_id,
            Message.role == MessageRole.ASSISTANT,
            or_(
                Message.blocks.contains([{"type": "tool_use", "tool": "email_read"}]),
                Message.blocks.contains([{"type": "tool_use", "tool": "email_search"}]),
            ),
        )
        .order_by(Message.created_at.asc(), Message.id.asc())
    )
    if before_message_id is not None:
        stmt = stmt.where(Message.id < before_message_id)
    rows = await db.execute(stmt)
    return reply_senders_from_messages(rows.scalars())


def _sender_from_headers(block: str) -> str | None:
    """The bare sender address from the first ``From: `` header line of an
    ``<email_content>`` block (before the first blank line), or None."""
    for line in block.splitlines():
        if not line.strip():
            break
        if line.startswith("From: "):
            address = parseaddr(line[6:].strip())[1].strip()
            return address if _MAIL_ADDRESS_RE.fullmatch(address) else None
    return None


async def list_outcomes(db: AsyncSession, session_id: uuid.UUID) -> list[EmailDraftOutcome]:
    """What the user did with the session's drafts, oldest first."""
    rows = await db.execute(
        select(EmailDraftOutcome)
        .where(EmailDraftOutcome.session_id == session_id)
        .order_by(EmailDraftOutcome.id)
    )
    return list(rows.scalars())


async def list_user_outcomes(
    db: AsyncSession, user_id: int, page: int, page_size: int
) -> tuple[list[tuple[EmailDraftOutcome, str | None]], int]:
    """One page of what the user did with their drafts across their
    sessions, newest first, each with its session's title; and how many
    there are in all. A deleted session's drafts are gone with it, and a
    click still in flight is not listed until it settles: read once, the
    page would go on calling it unconfirmed after it went out."""
    owned = (
        select(EmailDraftOutcome)
        .join(Session, Session.id == EmailDraftOutcome.session_id)
        .where(Session.user_id == user_id, Session.deleted_at.is_(None), _settled())
    )
    total = await db.scalar(owned.with_only_columns(func.count(EmailDraftOutcome.id)))
    rows = await db.execute(
        paginate(
            owned.add_columns(Session.title).order_by(
                EmailDraftOutcome.created_at.desc(), EmailDraftOutcome.id.desc()
            ),
            page,
            page_size,
        )
    )
    return [(outcome, title) for outcome, title in rows.tuples()], total or 0


async def act_on_draft(
    db: AsyncSession,
    user_id: int,
    session_id: uuid.UUID,
    tool_use_id: str,
    decision: EmailDraftDecision,
) -> EmailDraftOutcome:
    """Send the draft ``tool_use_id`` as the user approved it in
    ``decision``, or save it to their mailbox's drafts. The caller has
    checked the session is theirs.

    Commits, twice: the claim must be durable before the provider is asked,
    so that a second click finds it however the first one ends.

    Raises:
        EmailDraftNotFoundError: no draft by that call in this session.
        EmailDraftMailboxOffError: the draft's mailbox is not on here.
        EmailDraftInvalidError: not a message its provider can send.
        EmailDraftAlreadyHandledError: it was sent or saved already.
        MailAccessLostError: the grant no longer allows it.
        MailProviderUnavailableError: nothing was sent; try again.
        EmailAttachmentUnavailableError: an attachment could not be read;
            nothing was sent, try again.
        EmailSendUnconfirmedError: it may have been sent; never again.
    """
    draft, draft_blocks = await _draft_in_session(db, session_id, tool_use_id)
    mailbox = await _session_mailbox(db, user_id, session_id, draft.provider)
    _check_sendable(draft, decision)
    outbox = mail_outbox()
    if outbox is None:
        raise MailProviderUnavailableError("Mail cannot be sent here")
    reply_sender: str | None = None
    if draft.in_reply_to is not None:
        reply_sender = reply_senders_from_blocks(draft_blocks).get(draft.in_reply_to)
        if reply_sender is None:
            reply_sender = (await list_reply_senders(db, session_id)).get(draft.in_reply_to)
    kept = [file for file in draft.attachments if file.file_key in decision.attachments]
    attachments: tuple[MailAttachment, ...] = ()
    if kept:
        # Read before the claim, so a failure leaves no claim to release,
        # and outside a transaction: storage answers in its own time.
        await release_connection(db)
        attachments = await _read_attachments(kept)

    recorded_to = list(decision.to) or ([reply_sender] if reply_sender else [])
    outcome = EmailDraftOutcome(
        session_id=session_id,
        tool_use_id=tool_use_id,
        provider=draft.provider,
        action=decision.action,
        status=EmailDraftOutcomeStatus.PENDING,
        to=recorded_to,
        cc=list(decision.cc),
        subject=decision.subject,
        body=decision.body,
        attachments=[file.file_key for file in kept],
        edited=_edited(draft, decision, reply_sender=reply_sender),
    )
    db.add(outcome)
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        if violated_constraint(error) != _ONE_CLICK_PER_DRAFT:
            raise
        raise EmailDraftAlreadyHandledError("This draft has already been handled") from None

    mail = OutgoingMail(
        to=tuple(decision.to),
        cc=tuple(decision.cc),
        subject=decision.subject,
        body=decision.body,
        in_reply_to=draft.in_reply_to,
        attachments=attachments,
    )
    try:
        if decision.action is EmailDraftAction.SEND:
            resolved_to = await outbox.send(mailbox, mail)
        else:
            resolved_to = await outbox.save_draft(mailbox, mail)
    except MailServiceError as error:
        logger.warning(
            "Email draft %s in session %s, %s: %s",
            tool_use_id,
            session_id,
            decision.action,
            error,
        )
        # A send that may be out keeps its claim. A save that may be out
        # does not: a second copy in the drafts folder is the user's to
        # delete, while a draft that cannot be retried is lost to them.
        if isinstance(error, MailSendUnconfirmed) and decision.action is EmailDraftAction.SEND:
            raise EmailSendUnconfirmedError(str(error)) from error
        await db.delete(outcome)
        if isinstance(error, MailAccessLost):
            await accounts.mark_access_lost(db, mailbox.account_id)
            await db.commit()
            raise MailAccessLostError(str(error)) from error
        await db.commit()
        raise MailProviderUnavailableError(str(error)) from error

    # The user named nobody, so the provider chose the recipients — Gmail
    # looks up the sender it actually answers. That is who it went to,
    # ahead of the address parsed out of an earlier read.
    if not decision.to and resolved_to:
        outcome.to = list(resolved_to)
    outcome.status = EmailDraftOutcomeStatus.DONE
    outcome.completed_at = datetime.now(UTC)
    await db.commit()
    return outcome


async def report_outcomes(db: AsyncSession, session_id: uuid.UUID) -> list[str]:
    """What the agent is told of its drafts since it was last told: one
    reminder for each the user sent or saved, and one for each send whose
    outcome never arrived. Marks them told. Does not commit — in the
    enqueue's transaction, so a turn that is not enqueued tells nothing.

    The reminders carry no text the user wrote: they reach the model as the
    system's word, and a body can be anything pasted from anyone's email.
    Recipients are the only values from the request, and those passed the
    bare-address pattern."""
    outcomes = list(
        (
            await db.execute(
                select(EmailDraftOutcome)
                .where(
                    EmailDraftOutcome.session_id == session_id,
                    EmailDraftOutcome.reported_at.is_(None),
                    _settled(),
                )
                .order_by(EmailDraftOutcome.id)
            )
        ).scalars()
    )
    now = datetime.now(UTC)
    for outcome in outcomes:
        outcome.reported_at = now
    return [_report(outcome) for outcome in outcomes]


def _settled() -> ColumnElement[bool]:
    """Whether a draft's outcome is known: done, or a click whose answer
    has not come in :data:`_UNCONFIRMED_AFTER` and never will. One still in
    flight is neither yet."""
    return or_(
        EmailDraftOutcome.status == EmailDraftOutcomeStatus.DONE,
        and_(
            EmailDraftOutcome.status == EmailDraftOutcomeStatus.PENDING,
            EmailDraftOutcome.created_at < datetime.now(UTC) - _UNCONFIRMED_AFTER,
        ),
    )


def _report(outcome: EmailDraftOutcome) -> str:
    name = _PROVIDER_NAMES[outcome.provider]
    call = f"the email you drafted in call {outcome.tool_use_id}"
    if outcome.status is EmailDraftOutcomeStatus.PENDING:
        if outcome.action is EmailDraftAction.SAVE:
            return (
                f"The user tried to save {call} to their {name} drafts; whether it was "
                "saved is unknown — they can check their Drafts folder."
            )
        return (
            f"The user tried to send {call} from {name}; whether it went out is "
            "unknown — they were asked to check their Sent folder. Do not offer to "
            "send it again."
        )
    done = (
        f"sent {call} from {name}"
        if outcome.action is EmailDraftAction.SEND
        else f"saved {call} to their {name} drafts, unsent"
    )
    how = (
        "after editing it (the final text is not repeated here)"
        if outcome.edited
        else "as you wrote it"
    )
    lines = [
        f"The user {done}, {how}.",
        f"To: {', '.join(outcome.to) or 'the original sender'}",
    ]
    if outcome.cc:
        lines.append(f"Cc: {', '.join(outcome.cc)}")
    return "\n".join(lines)


async def _draft_in_session(
    db: AsyncSession, session_id: uuid.UUID, tool_use_id: str
) -> tuple[EmailDraft, Sequence[Mapping[str, Any]]]:
    rows = await db.execute(
        select(Message.blocks).where(
            Message.session_id == session_id,
            Message.role == MessageRole.ASSISTANT,
            Message.blocks.contains([{"type": "tool_use", "tool_use_id": tool_use_id}]),
        )
    )
    for blocks in rows.scalars():
        draft = email_draft(blocks, tool_use_id)
        if draft is not None:
            return draft, blocks
    raise EmailDraftNotFoundError(f"No email draft {tool_use_id} in this session")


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
        raise EmailDraftMailboxOffError(f"No {provider} mailbox is on in this session")
    return Mailbox(
        provider=account.provider,
        account_id=account.external_account_id,
        owner_id=account.external_user_id,
    )


def _check_sendable(draft: EmailDraft, decision: EmailDraftDecision) -> None:
    """Whether the message is one its provider sends as written, so what
    the user approved is what goes out (see
    :class:`~app.integrations.mail.protocol.OutgoingMail`). The draft, not
    the request, says whether it is a reply, and which files it has."""
    drafted = {attachment.file_key for attachment in draft.attachments}
    if not drafted.issuperset(decision.attachments):
        raise EmailDraftInvalidError("Only the draft's own attachments can go with it")
    reply = draft.in_reply_to is not None
    if (
        decision.attachments
        and decision.action is EmailDraftAction.SAVE
        and not saves_with_attachments(draft.provider, reply=reply)
    ):
        raise EmailDraftInvalidError("This reply cannot be saved with attachments")
    if not reply:
        # To, specifically: Outlook will not send a message that has only Cc.
        if not decision.to:
            raise EmailDraftInvalidError("A new message needs a recipient")
        return
    if decision.subject:
        raise EmailDraftInvalidError("A reply keeps its conversation's subject")
    if draft.provider is MailProvider.OUTLOOK and decision.to:
        raise EmailDraftInvalidError("An Outlook reply goes to the original sender")


def _gmail_reply_to(addresses: Sequence[str], reply_sender: str | None) -> Sequence[str]:
    """A Gmail reply with nobody named goes to the original sender, once known.
    Naming that sender and leaving ``to`` empty are the same message."""
    if addresses:
        return addresses
    return (reply_sender,) if reply_sender else ()


def _edited(
    draft: EmailDraft, decision: EmailDraftDecision, *, reply_sender: str | None = None
) -> bool:
    """Whether the user changed the draft. Recipients compare as a set,
    without regard to case — mail services ignore both, and so does the
    card's own check, so the agent is never told of an edit the card did
    not show. Nor is a field the provider decides on a reply — the subject,
    and an Outlook reply's To — which the card sends empty whatever the
    draft said. On a Gmail reply whose original sender is known, leaving
    ``to`` empty and naming that sender are equivalent."""
    reply = draft.in_reply_to is not None
    to_decided = reply and draft.provider is MailProvider.OUTLOOK
    if reply and draft.provider is MailProvider.GMAIL:
        before_to = _gmail_reply_to(draft.to, reply_sender)
        after_to = _gmail_reply_to(decision.to, reply_sender)
    else:
        before_to = draft.to
        after_to = decision.to
    return (
        (not to_decided and _recipients(after_to) != _recipients(before_to))
        or _recipients(decision.cc) != _recipients(draft.cc)
        or (not reply and decision.subject != draft.subject)
        or decision.body != draft.body
        or set(decision.attachments) != {file.file_key for file in draft.attachments}
    )


async def _read_attachments(
    attachments: Sequence[DraftAttachment],
) -> tuple[MailAttachment, ...]:
    """``attachments`` with their bytes, read from storage. Nothing is sent
    yet, so a read that fails says only that.

    Raises:
        EmailAttachmentUnavailableError: storage did not give one back.
    """
    try:
        contents = await asyncio.gather(
            *(
                asyncio.to_thread(
                    file_storage.download, file_storage.SESSION_FILE_POLICY, attachment.file_key
                )
                for attachment in attachments
            )
        )
    except (BotoCoreError, ClientError) as error:
        raise EmailAttachmentUnavailableError(
            f"Could not read an attachment: {type(error).__name__}"
        ) from error
    return tuple(
        MailAttachment(
            filename=attachment.filename, mime_type=attachment.mime_type, content=content
        )
        for attachment, content in zip(attachments, contents, strict=True)
    )


def _draft_attachments(files: Any) -> tuple[DraftAttachment, ...]:
    """The files on an ``email_draft`` result, as the worker recorded them
    (its ``FileAsset``). Should one no longer read as a file, the draft has
    none, and a request naming any is refused rather than sent short."""
    if not isinstance(files, list):
        return ()
    attachments: list[DraftAttachment] = []
    for file in files:
        if not isinstance(file, Mapping):
            return ()
        file_key, filename = file.get("file_key"), file.get("filename")
        if not (isinstance(file_key, str) and isinstance(filename, str)):
            return ()
        mime_type = file.get("mime_type")
        attachments.append(
            DraftAttachment(
                file_key=file_key,
                filename=filename,
                mime_type=mime_type if isinstance(mime_type, str) else "application/octet-stream",
            )
        )
    return tuple(attachments)


def _recipients(addresses: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted(address.casefold() for address in addresses))


def _addresses(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(address.strip() for address in value if isinstance(address, str))
