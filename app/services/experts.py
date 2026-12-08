"""Looking up experts — shared by the experts routes and session creation."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ExpertNotFoundError
from app.models.expert import Expert, ExpertStatus


async def require_published_expert(db: AsyncSession, expert_id: int) -> Expert:
    """The published expert with *expert_id*.

    Raises:
        ExpertNotFoundError: there is none.
    """
    expert = await db.scalar(
        select(Expert).where(Expert.id == expert_id, Expert.status == ExpertStatus.PUBLISHED)
    )
    if expert is None:
        raise ExpertNotFoundError(f"No expert with id {expert_id}.")
    return expert
