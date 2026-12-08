"""Topic analyses of hosted meetings made before topic analysis was
retired: what a meeting discussed, matter by matter, one analysis per user
and meeting.

No new analysis is made. One that exists still seeds the meeting's related
meeting suggestions (:mod:`app.services.meeting.matters`), and goes when
its meeting is deleted.
"""

from collections.abc import Sequence

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.meeting_topic_analysis import MeetingTopicAnalysis
from app.schemas.meeting import TopicList


async def read_topics(db: AsyncSession, user_id: int, remote_id: str) -> TopicList | None:
    """The user's analysis of the meeting, if there is one. Read here only:
    Meeting is not asked."""
    row = await db.get(MeetingTopicAnalysis, (user_id, remote_id))
    if row is None:
        return None
    return TopicList.model_validate(
        {"language": row.language, "created_at": row.created_at, "items": row.topics}
    )


async def forget(db: AsyncSession, user_id: int, remote_ids: Sequence[str]) -> None:
    """Drop the user's analyses of meetings that are gone. The caller
    commits."""
    await db.execute(
        delete(MeetingTopicAnalysis).where(
            MeetingTopicAnalysis.user_id == user_id,
            MeetingTopicAnalysis.meeting_id.in_(remote_ids),
        )
    )
