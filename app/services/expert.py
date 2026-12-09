"""Experts in use — shared by the experts routes, session creation, the
message endpoint and enqueue.

An expert is used in two ways, as in MeetingOS: a conversation started under
it (``session.expert_id``: the role, in the system prompt, every turn), or
one message that brings it in (its instructions as that turn's reminder,
its skills that turn's). Either way only a *ready* expert is used — one
that is published and whose every skill is a live OFFICIAL skill. One that
stops being ready is refused, not run as something less than what the user
picked: a conversation started under it stops taking messages.
"""

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ExpertNotFoundError, ExpertUnavailableError
from app.models.expert import Expert, ExpertStatus
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.services.localized_text import DEFAULT_LOCALE


async def live_official_skills(db: AsyncSession, names: Iterable[str]) -> dict[str, Skill]:
    """The live OFFICIAL skills among *names*, by name."""
    wanted = set(names)
    if not wanted:
        return {}
    rows = await db.scalars(
        select(Skill).where(
            Skill.name.in_(wanted),
            Skill.origin == SkillOrigin.OFFICIAL,
            Skill.status == SkillStatus.PUBLISHED,
        )
    )
    return {skill.name: skill for skill in rows}


def is_ready(expert: Expert, live_skills: dict[str, Skill]) -> bool:
    return all(name in live_skills for name in expert.skills)


async def require_published_expert(db: AsyncSession, expert_id: int) -> Expert:
    """The published expert with *expert_id* — to read, ready or not.

    Raises:
        ExpertNotFoundError: there is none.
    """
    expert = await db.scalar(
        select(Expert).where(Expert.id == expert_id, Expert.status == ExpertStatus.PUBLISHED)
    )
    if expert is None:
        raise ExpertNotFoundError(f"No expert with id {expert_id}.")
    return expert


async def require_published_experts(db: AsyncSession, expert_ids: Iterable[int]) -> None:
    """Check every one of *expert_ids* is a published expert, in one query.

    Raises:
        ExpertNotFoundError: one is not.
    """
    wanted = set(expert_ids)
    if not wanted:
        return
    found = set(
        await db.scalars(
            select(Expert.id).where(Expert.id.in_(wanted), Expert.status == ExpertStatus.PUBLISHED)
        )
    )
    missing = wanted - found
    if missing:
        raise ExpertNotFoundError(f"No expert with id {min(missing)}.")


async def require_ready_expert(db: AsyncSession, expert_id: int) -> Expert:
    """The expert with *expert_id*, to use.

    Raises:
        ExpertUnavailableError: not published, or a skill it carries is gone.
    """
    try:
        expert = await require_published_expert(db, expert_id)
    except ExpertNotFoundError as exc:
        raise ExpertUnavailableError(f"Expert {expert_id} is not published.") from exc
    if not is_ready(expert, await live_official_skills(db, expert.skills)):
        raise ExpertUnavailableError(f"Expert {expert_id} carries a skill that is gone.")
    return expert


def render_expert_reminder(expert: Expert) -> str:
    """What the agent is told when one message brings *expert* in: the
    role for this message, in the expert's own words. English around it,
    like the rest of the agent's system-side text."""
    return (
        f'The user brought in the expert "{expert.display_name}" for this message. '
        "Answer it in that role, following the expert's instructions:\n"
        f"<expert_instructions>\n{expert.instructions}\n</expert_instructions>"
    )


def resolve_starters(starters_i18n: dict[str, list[str]] | None, locale: str) -> list[str]:
    """The starters for *locale*, else the default language's, else none."""
    if not starters_i18n:
        return []
    return starters_i18n.get(locale) or starters_i18n.get(DEFAULT_LOCALE) or []
