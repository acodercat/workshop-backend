"""Sending finished turns back to the chats they belong to: in order, once.

A chat is owed every turn its session ends after the chat took the session
up — the ones its own messages started, and any the user started from the
page meanwhile. ``delivered_turn_id`` on the conversation is the cursor: a
pass sends the ended turns beyond it, oldest first, and moves it past each
one sent.

A turn's answer is the assistant message the worker wrote when it ended.
``message`` has no turn column, but the worker writes the message and the
turn's ``terminated_at`` in one transaction, where ``now()`` is a single
instant — so the turn's assistant message is the one whose ``created_at``
equals its ``terminated_at``. A turn ended by the backend's recovery wrote
none; the chat is told it failed.

**Once**, as far as a platform allows: the cursor moves only after the
platform took the message, and every attempt at a turn carries the same
idempotency key. A crash between the two repeats the send, which a platform
that dedupes drops.

**In order, but not stuck.** A turn that could not be sent holds back its
chat's later turns until the next pass. Once it has been failing for
:data:`_GIVE_UP_AFTER_SECONDS` it is given up on — logged, and the cursor
moved past it — so one turn the platform will never take cannot silence the
chat. Measured in time, not passes: a pass runs whenever any turn anywhere
ends, so a count of passes would give up on a platform's short bad spell as
fast as the deployment is busy. Only failures in a row count: a pass that
finds the turn's channel closed restarts its clock, so the time a
connection was down is not held against the first send after it is back.
The clock is the process's own; a restart starts every turn's afresh.

Only accounts whose channel this process holds are served — a reply goes
out on the connection its account is on.
"""

import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.integrations.im.protocol import ChatChannel, OutboundMessage, Recipient
from app.models.im_conversation import ImConversation
from app.models.message import Message, MessageRole
from app.models.session_turn import OPEN_TURN_STATUSES, SessionTurn
from app.services import file_storage
from app.services.im.rendering import (
    FILE_LINK_LIFETIME,
    DeliveredFile,
    delivered_file_assets,
    render_turn,
)

logger = logging.getLogger(__name__)

# Long enough to ride out a platform's bad spell; short enough that a turn
# the platform will never take does not hold its chat's later ones for long.
_GIVE_UP_AFTER_SECONDS = 600


class Outbox:
    """The turns owed to chats: since when each has failed to go, and what
    it was composed as."""

    def __init__(self) -> None:
        # Turn id → when its first failed send was, on the monotonic clock.
        self._failing_since: dict[int, float] = {}
        # Turn id → the message composed for a turn not sent yet. A retry
        # sends this one, not a new composition: file links are signed
        # afresh each time and can change length, which moves where a long
        # answer is cut — and the pieces a channel skips are counted.
        self._composed: dict[int, OutboundMessage | None] = {}

    async def deliver_due(self, channels: Mapping[int, ChatChannel]) -> int:
        """One pass over the chats of the accounts in ``channels`` (by
        account id). Returns how many turns were sent."""
        if not channels:
            return 0
        async with AsyncSessionLocal() as db:
            due = await _due_turns(db, list(channels))
        # A turn no longer due — sent by a pass elsewhere, its chat moved to
        # another session, its account gone or held by another host — is
        # never tried here again: its clock goes with it.
        due_ids = {turn.id for _conversation, turn in due}
        self._failing_since = {
            turn_id: since for turn_id, since in self._failing_since.items() if turn_id in due_ids
        }
        self._composed = {
            turn_id: message for turn_id, message in self._composed.items() if turn_id in due_ids
        }
        sent = 0
        stalled: set[int] = set()
        for conversation, turn in due:
            channel = channels.get(conversation.account_id)
            if channel is None:
                self._failing_since.pop(turn.id, None)
                continue
            if conversation.id in stalled:
                continue
            if await self._deliver(channel, conversation, turn):
                sent += 1
            else:
                stalled.add(conversation.id)
        return sent

    async def _deliver(
        self, channel: ChatChannel, conversation: ImConversation, turn: SessionTurn
    ) -> bool:
        """Send one turn and move the cursor past it, or note the failure
        and, once the turn has failed for long enough, give it up. False
        while it is still owed.

        No database session is open while the platform is called: a send
        of several pieces can take a minute, and a connection held that
        long is one the rest of the backend waits for."""
        try:
            if turn.id not in self._composed:
                self._composed[turn.id] = await _compose(turn)
            message = self._composed[turn.id]
            if message is not None:
                await channel.send(
                    Recipient(conversation.external_chat_id, conversation.reply_context), message
                )
            await _advance(conversation, turn)
        except Exception as failure:
            failing_for = time.monotonic() - self._failing_since.setdefault(
                turn.id, time.monotonic()
            )
            if failing_for < _GIVE_UP_AFTER_SECONDS:
                logger.info("im outbox: turn %s not sent yet — %r", turn.id, failure)
                return False
            logger.error(
                "im outbox: turn %s given up after %.0f s — %r", turn.id, failing_for, failure
            )
            await _advance(conversation, turn)
        self._failing_since.pop(turn.id, None)
        self._composed.pop(turn.id, None)
        return True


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


async def _compose(turn: SessionTurn) -> OutboundMessage | None:
    """What the chat is owed for ``turn``, or ``None`` if nothing."""
    async with AsyncSessionLocal() as db:
        blocks = await _answer_blocks(db, turn)
    markdown = render_turn(turn.status, turn.termination_reason, blocks, _signed(blocks))
    if markdown is None:
        return None
    return OutboundMessage(idempotency_key=f"turn-{turn.id}", markdown=markdown)


async def _advance(conversation: ImConversation, turn: SessionTurn) -> None:
    """Move the chat's cursor past ``turn`` — never backwards, whatever
    order two passes land in."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(ImConversation)
            .where(
                ImConversation.id == conversation.id,
                ImConversation.delivered_turn_id < turn.id,
            )
            .values(delivered_turn_id=turn.id)
        )
        await db.commit()


async def _answer_blocks(db: AsyncSession, turn: SessionTurn) -> list[dict[str, Any]]:
    """The blocks of the assistant message the turn wrote — see the module
    docstring for why its timestamp identifies it."""
    if turn.terminated_at is None:
        return []
    rows = await db.execute(
        select(Message.blocks)
        .where(
            Message.session_id == turn.session_id,
            Message.role == MessageRole.ASSISTANT,
            Message.created_at == turn.terminated_at,
        )
        .order_by(Message.id)
    )
    return [block for blocks in rows.scalars().all() for block in blocks]


def _signed(blocks: list[dict[str, Any]]) -> list[DeliveredFile]:
    """The turn's delivered files with a download link each. A chat keeps
    its messages, so the links last far longer than the page's do."""
    return [
        DeliveredFile(
            filename=asset["filename"],
            url=file_storage.generate_download_url(
                file_storage.SESSION_FILE_POLICY,
                asset["file_key"],
                asset["filename"],
                expires_in=int(FILE_LINK_LIFETIME.total_seconds()),
            )[0],
        )
        for asset in delivered_file_assets(blocks)
    ]
