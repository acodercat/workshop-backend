"""The conversation a meeting's Q&A tab continues: the user's latest
conversation that asked about the meeting — a message of theirs pointing
the agent at it, from that tab or the composer — so the tab finds it on
any device."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message import Message, MessageRole
from app.models.session import Session


async def latest(db: AsyncSession, user_id: int, meeting_id: str) -> uuid.UUID | None:
    """The id of the user's live session with the newest message about
    ``meeting_id`` (``meeting-<id>``); ``None`` without one."""
    return await db.scalar(
        select(Message.session_id)
        .join(Session, Session.id == Message.session_id)
        .where(
            Session.user_id == user_id,
            Session.deleted_at.is_(None),
            Message.role == MessageRole.USER,
            # A message's meetings are kept on its text block.
            Message.blocks.contains([{"meetings": [{"id": meeting_id}]}]),
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )
