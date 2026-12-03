"""Sending finished turns back to the chats they belong to: in order, once.

A chat is owed every turn its session ends after the chat took the session
up — the ones its own messages started, the ones the session's queue sent
on, and any the user started from the page meanwhile. ``delivered_turn_id``
on the conversation is the cursor: a pass sends the ended turns beyond it,
oldest first, and moves it past each one sent.

A turn's answer is the assistant message the worker wrote when it ended.
``message`` has no turn column, but the worker writes the message and the
turn's ``terminated_at`` in one transaction, and a session has one open
turn at a time — so the assistant messages stamped within a turn's
``created_at``–``terminated_at`` are that turn's and no other's. A turn
ended by the backend's recovery wrote none; the chat is told it failed.

**Once**, as far as a platform allows: the cursor moves only after the
platform took the message, and every attempt at a turn carries the same
idempotency key. A crash between the two repeats the send, which a platform
that dedupes drops.

Only accounts whose channel this process holds are served — a reply goes
out on the connection its account is on.
"""

import logging
from collections.abc import Mapping, Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.integrations.im.protocol import (
    ChannelError,
    ChannelRejected,
    ChatChannel,
    OutboundMessage,
    Recipient,
)
from app.models.im_conversation import ImConversation
from app.models.message import Message, MessageRole
from app.models.session_turn import OPEN_TURN_STATUSES, SessionTurn
from app.services import file_storage
from app.services.im.rendering import DeliveredFile, delivered_file_assets, render_turn

logger = logging.getLogger(__name__)


async def deliver_due(channels: Mapping[int, ChatChannel]) -> int:
    """One pass over the chats of the accounts in ``channels`` (by account
    id). Returns how many turns were sent."""
    if not channels:
        return 0
    async with AsyncSessionLocal() as db:
        due = await _due_turns(db, list(channels))
    sent = 0
    stalled: set[int] = set()
    for conversation, turn in due:
        # In order within a chat: a turn that could not be sent holds back
        # the ones after it until the next pass.
        if conversation.id in stalled:
            continue
        channel = channels.get(conversation.account_id)
        if channel is None:
            continue
        try:
            async with AsyncSessionLocal() as db:
                delivered = await _deliver(db, channel, conversation, turn)
        except Exception:
            # One turn's trouble is its chat's alone: it is tried again on
            # the next pass, and other chats go on meanwhile.
            logger.exception("im outbox: turn %s failed", turn.id)
            delivered = False
        if delivered:
            sent += 1
        else:
            stalled.add(conversation.id)
    return sent


async def _due_turns(
    db: AsyncSession, account_ids: Sequence[int]
) -> list[tuple[ImConversation, SessionTurn]]:
    """Every ended turn beyond its chat's cursor, oldest first per chat."""
    rows = await db.execute(
        select(ImConversation, SessionTurn)
        .join(SessionTurn, SessionTurn.session_id == ImConversation.session_id)
        .where(
            ImConversation.account_id.in_(account_ids),
            SessionTurn.id > ImConversation.delivered_turn_id,
            SessionTurn.status.not_in(OPEN_TURN_STATUSES),
        )
        .order_by(ImConversation.id, SessionTurn.id)
    )
    return [(conversation, turn) for conversation, turn in rows.all()]


async def _deliver(
    db: AsyncSession, channel: ChatChannel, conversation: ImConversation, turn: SessionTurn
) -> bool:
    """Send one turn to its chat and move the cursor past it. False when
    the platform could not take it now — the cursor stays, for the next
    pass to try again."""
    blocks = await _answer_blocks(db, turn)
    markdown = render_turn(turn.status, turn.termination_reason, blocks, _signed(blocks))
    if markdown is not None:
        try:
            await channel.send(
                Recipient(conversation.external_chat_id, conversation.reply_context),
                OutboundMessage(idempotency_key=f"turn-{turn.id}", markdown=markdown),
            )
        except ChannelRejected as rejection:
            # The platform will never take it; holding the chat's later
            # turns behind it would lose them too.
            logger.warning("im outbox: turn %s not deliverable — %s", turn.id, rejection)
        except ChannelError as failure:
            logger.info("im outbox: turn %s not sent yet — %s", turn.id, failure)
            return False
    await db.execute(
        update(ImConversation)
        .where(
            ImConversation.id == conversation.id,
            ImConversation.delivered_turn_id < turn.id,
        )
        .values(delivered_turn_id=turn.id)
    )
    await db.commit()
    return True


async def _answer_blocks(db: AsyncSession, turn: SessionTurn) -> list[dict]:
    """The blocks of the assistant message(s) the turn wrote — see the
    module docstring for why the timestamps identify them."""
    if turn.terminated_at is None:
        return []
    rows = await db.execute(
        select(Message.blocks)
        .where(
            Message.session_id == turn.session_id,
            Message.role == MessageRole.ASSISTANT,
            Message.created_at >= turn.created_at,
            Message.created_at <= turn.terminated_at,
        )
        .order_by(Message.id)
    )
    return [block for blocks in rows.scalars().all() for block in blocks]


def _signed(blocks: list[dict]) -> list[DeliveredFile]:
    """The turn's delivered files with a download link each. A chat cannot
    hold the file itself yet, so it gets the link the page would fetch."""
    return [
        DeliveredFile(
            filename=asset["filename"],
            url=file_storage.generate_download_url(
                file_storage.SESSION_FILE_POLICY, asset["file_key"], asset["filename"]
            )[0],
        )
        for asset in delivered_file_assets(blocks)
    ]
