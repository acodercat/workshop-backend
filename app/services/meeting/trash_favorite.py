"""A favorite to put back when a meeting leaves the recycle bin.

Meeting keeps favorite and trash apart, and a trashed meeting stays in the
favorites list. Trashing one here takes the favorite off, and this row is
what puts it back on restore. One per meeting, for the user who trashed it.
"""

from collections.abc import Sequence

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.meeting_trash_favorite import MeetingTrashFavorite


async def keep(db: AsyncSession, user_id: int, remote_id: str) -> None:
    """Keep that ``remote_id`` was favorited. The caller commits."""
    await db.execute(
        insert(MeetingTrashFavorite)
        .values(user_id=user_id, meeting_id=remote_id)
        .on_conflict_do_nothing(index_elements=["user_id", "meeting_id"])
    )


async def kept(db: AsyncSession, user_id: int, remote_id: str) -> bool:
    """Whether restore should turn the favorite back on."""
    return await db.get(MeetingTrashFavorite, (user_id, remote_id)) is not None


async def forget(db: AsyncSession, user_id: int, remote_ids: Sequence[str]) -> None:
    """Drop what was kept. The caller commits."""
    await db.execute(
        delete(MeetingTrashFavorite).where(
            MeetingTrashFavorite.user_id == user_id,
            MeetingTrashFavorite.meeting_id.in_(remote_ids),
        )
    )
