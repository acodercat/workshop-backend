"""What a message arriving on a connected account does.

Most become a turn: the chat's session is found or opened, and the message
goes to it through the same ``queue_user_message`` a message typed on the
page takes — refused, billed and run exactly as that one would be — and the
chat is told the work has started. While a turn is running the message is
refused with a word to try again when it ends: a chat has no queue to show
or reorder, and a message kept waiting there could be held or overtaken
without the user seeing why.

**Once.** Platforms redeliver, so the message's id is recorded
(``im_inbound``) in the transaction that acts on it: ``queue_user_message``
commits, and the record, the session and the chat's pointer to it ride that
commit. A second arrival fails the insert and does nothing. A message the
session refuses is recorded on its own, so the refusal is said once too.

**To its owner only.** A message from anyone else, or in a group, is
dropped without a word; an account nobody has claimed answers only to its
claim code (:mod:`.accounts`).

Sending a new-session command points the chat at a fresh session with its
next message. A turn still running in the session it leaves finishes there
and is not sent to the chat.

**Never wedging the feed.** A message the inbox fails on for a reason of
its own — not a refusal — is tried a few times and then given up on, so one
bad message cannot stop the account's later ones. The feed has moved past
it, so the chat is asked to send it again rather than left waiting for an
answer that will not come.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

import redis.asyncio as aioredis
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.errors import (
    AppError,
    ConcurrentTaskLimitError,
    GenerationInProgressError,
    InsufficientCreditsError,
)
from app.integrations.im.protocol import ChannelError, InboundMessage, Recipient
from app.models.im_account import ImAccount, ImAccountStatus
from app.models.im_conversation import ImConversation
from app.models.im_inbound import ImInbound
from app.models.session import DEFAULT_THINKING_EFFORT, AgentType, Session, Tier
from app.models.user import User, UserStatus
from app.services.im import accounts
from app.services.im.briefing import CHAT_REMINDER
from app.services.im.notices import Notice
from app.services.session import build_session, queue_user_message
from app.services.session.title import title_from_first_line

logger = logging.getLogger(__name__)

NEW_SESSION_COMMAND = "/new"

# How long a taken message's id is kept to recognise it again. Far longer
# than any platform redelivers for.
_INBOUND_RETENTION = timedelta(days=7)

# The cursor of a chat whose session was opened for it: the session has no
# turns yet, so every one it runs is the chat's to hear about.
_NOTHING_DELIVERED = 0

# What the chat is told when the session will not take its message.
_REFUSALS: dict[type[AppError], Notice] = {
    GenerationInProgressError: Notice.BUSY,
    InsufficientCreditsError: Notice.INSUFFICIENT_CREDITS,
    ConcurrentTaskLimitError: Notice.TOO_MANY_TASKS,
}

# How often a message the inbox fails on is tried before it is dropped, and
# the pause before each retry.
_ATTEMPTS = 3
_RETRY_SECONDS = 1.0


class Inbox:
    """One account's :class:`~app.integrations.im.protocol.InboundSink`.

    ``sealed_credential`` is the credential the account's channel was opened
    with; the cursor is recorded only while it is still the account's.
    ``say`` sends a line back on the account's channel; it is how the
    service's own notices reach the chat.
    """

    def __init__(
        self,
        account_id: int,
        sealed_credential: str,
        redis: aioredis.Redis,
        say: Callable[[Recipient, str], Awaitable[None]],
    ) -> None:
        self._account_id = account_id
        self._sealed_credential = sealed_credential
        self._redis = redis
        self._say = say

    async def receive(self, message: InboundMessage) -> None:
        notice = await self._take(message)
        if notice is None:
            return
        try:
            await self._say(Recipient(message.chat_id, message.reply_context), notice.value)
        except ChannelError:
            # The message is taken either way; only the courtesy is lost.
            logger.warning("im inbox: account %s — notice not sent", self._account_id)

    async def _take(self, message: InboundMessage) -> Notice | None:
        """``take_message``, tried again on a failure of the inbox's own and
        given up on after the last attempt with :attr:`Notice.REFUSED` — to a
        direct chat only, a group being dropped without a word whatever
        happens. Who sent it is not known by then (the owner is read from the
        database that failed), so a stranger may hear it too; it says nothing
        about the account."""
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                return await take_message(self._redis, self._account_id, message)
            except Exception:
                if attempt == _ATTEMPTS:
                    logger.exception(
                        "im inbox: account %s — message %s given up on",
                        self._account_id,
                        message.message_id,
                    )
                    return Notice.REFUSED if message.direct else None
                await asyncio.sleep(_RETRY_SECONDS * attempt)
        return None

    async def checkpoint(self, cursor: str) -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(ImAccount)
                .where(
                    ImAccount.id == self._account_id,
                    ImAccount.encrypted_credential == self._sealed_credential,
                )
                .values(receive_cursor=cursor)
            )
            await db.commit()


async def take_message(
    redis: aioredis.Redis, account_id: int, message: InboundMessage
) -> Notice | None:
    """Act on one arriving message, once. Returns what the service should
    say back in the chat, if anything."""
    async with AsyncSessionLocal() as db:
        account = await _answering_account(db, account_id)
        if account is None or not message.direct:
            return None
        if not await _record(db, account.id, message.message_id):
            return None
        try:
            notice = await _act(db, redis, account, message)
        except AppError as refusal:
            # Undo whatever was staged for the turn, and keep only the
            # record: the refusal is this message's answer, said once.
            await db.rollback()
            await _record(db, account_id, message.message_id)
            await db.commit()
            logger.info("im inbox: account %s — refused: %s", account_id, refusal.error_type)
            return _REFUSALS.get(type(refusal), Notice.REFUSED)
        await db.commit()
        return notice


async def _answering_account(db: AsyncSession, account_id: int) -> ImAccount | None:
    """The account, if it should answer at all: still connected, its user
    still active. Reached without authentication, so both are checked
    here."""
    return (
        await db.execute(
            select(ImAccount)
            .join(User, User.id == ImAccount.user_id)
            .where(
                ImAccount.id == account_id,
                ImAccount.status == ImAccountStatus.ACTIVE,
                User.status == UserStatus.ACTIVE,
            )
        )
    ).scalar_one_or_none()


async def _record(db: AsyncSession, account_id: int, message_id: str) -> bool:
    """Record that the account took this message. False when it already
    had."""
    inserted = await db.execute(
        insert(ImInbound)
        .values(account_id=account_id, external_message_id=message_id)
        .on_conflict_do_nothing(constraint="uq_im_inbound_account_message")
        .returning(ImInbound.id)
    )
    return inserted.scalar_one_or_none() is not None


async def _act(
    db: AsyncSession, redis: aioredis.Redis, account: ImAccount, message: InboundMessage
) -> Notice | None:
    """Decide what the message is and do it. Nothing here commits unless a
    turn starts — ``queue_user_message`` does that."""
    if account.owner_external_id is None:
        if not await accounts.redeem_claim_code(redis, account.id, message.text):
            return Notice.UNCLAIMED
        account.owner_external_id = message.sender_id
        return Notice.CLAIMED
    if message.sender_id != account.owner_external_id:
        return None
    text = message.text.strip()
    if not text:
        return Notice.TEXT_ONLY
    if text == NEW_SESSION_COMMAND:
        await db.execute(
            delete(ImConversation).where(
                ImConversation.account_id == account.id,
                ImConversation.external_chat_id == message.chat_id,
            )
        )
        return Notice.NEW_SESSION
    session = await _session_for(db, account, message, text)
    await queue_user_message(
        db,
        redis,
        session,
        content=text,
        files=[],
        reminders=[CHAT_REMINDER],
        thinking_effort=session.thinking_effort,
    )
    return Notice.STARTED


async def _session_for(
    db: AsyncSession, account: ImAccount, message: InboundMessage, text: str
) -> Session:
    """The session the chat talks to, held under its row lock, with the
    chat's latest ``reply_context`` noted. Opened now if the chat has none,
    or if the one it had was deleted on the page."""
    conversation = (
        await db.execute(
            select(ImConversation).where(
                ImConversation.account_id == account.id,
                ImConversation.external_chat_id == message.chat_id,
            )
        )
    ).scalar_one_or_none()
    if conversation is None:
        session = await _open_session(db, account, text)
        conversation = ImConversation(
            account_id=account.id,
            external_chat_id=message.chat_id,
            session_id=session.id,
            delivered_turn_id=_NOTHING_DELIVERED,
        )
        db.add(conversation)
    else:
        session = await _live_session(db, conversation.session_id) or await _reopen(
            db, account, conversation, text
        )
    conversation.reply_context = message.reply_context
    return session


async def _reopen(
    db: AsyncSession, account: ImAccount, conversation: ImConversation, text: str
) -> Session:
    """Point a chat whose session was deleted at a new one."""
    session = await _open_session(db, account, text)
    conversation.session_id = session.id
    conversation.delivered_turn_id = _NOTHING_DELIVERED
    return session


async def _live_session(db: AsyncSession, session_id: uuid.UUID) -> Session | None:
    return (
        await db.execute(
            select(Session)
            .where(Session.id == session_id, Session.deleted_at.is_(None))
            .with_for_update()
        )
    ).scalar_one_or_none()


async def _open_session(db: AsyncSession, account: ImAccount, first_message: str) -> Session:
    """A new session for a chat, at the tier the page creates sessions at,
    named by the message that opens it and marked with the platform it came
    from. A chat has no thinking selector, so it thinks at the level a
    request that names none gets."""
    session = await build_session(
        db,
        user_id=account.user_id,
        title=title_from_first_line(first_message) or None,
        tier=Tier.FAST,
        agent_type=AgentType.FULL,
        thinking_effort=DEFAULT_THINKING_EFFORT,
        connector_ids=[],
        mail_account_ids=[],
        project_id=None,
        expert_id=None,
        mail_conversation=False,
    )
    session.im_platform = account.platform
    return session


async def sweep_inbound(db: AsyncSession) -> None:
    """Forget the ids of messages taken long ago."""
    await db.execute(
        delete(ImInbound).where(ImInbound.received_at < func.now() - _INBOUND_RETENTION)
    )
