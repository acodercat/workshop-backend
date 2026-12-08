"""Reading experts — shared by the experts routes, session creation and
enqueue. Only a published expert is ever read: a staged one reaches nobody,
and a retired one's conversations go on as plain ones."""

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ExpertNotFoundError
from app.models.expert import Expert, ExpertStatus
from app.services.localized_text import DEFAULT_LOCALE


def published_expert_query(expert_id: int) -> Select[tuple[Expert]]:
    return select(Expert).where(Expert.id == expert_id, Expert.status == ExpertStatus.PUBLISHED)


async def published_expert(db: AsyncSession, expert_id: int) -> Expert | None:
    return await db.scalar(published_expert_query(expert_id))


async def require_published_expert(db: AsyncSession, expert_id: int) -> Expert:
    """:func:`published_expert`, or 404.

    Raises:
        ExpertNotFoundError: there is none.
    """
    expert = await published_expert(db, expert_id)
    if expert is None:
        raise ExpertNotFoundError(f"No expert with id {expert_id}.")
    return expert


def resolve_starters(starters_i18n: dict[str, list[str]] | None, locale: str) -> list[str]:
    """The starters for *locale*, else the default language's, else none."""
    if not starters_i18n:
        return []
    return starters_i18n.get(locale) or starters_i18n.get(DEFAULT_LOCALE) or []
