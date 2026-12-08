"""Experts: the roles a user can start a conversation under.

Read-only here — experts are loaded by ``scripts/upload_expert.py``.
Starting a conversation under one is ``POST /sessions`` with
``expert_id``; bringing one into a message is ``expert_id`` on
``POST /sessions/{id}/messages``.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.models.expert import Expert, ExpertStatus
from app.models.skill import Skill
from app.models.user import User
from app.schemas.expert import ExpertDetailResponse, ExpertResponse, ExpertSkill
from app.services.expert import (
    is_ready,
    live_official_skills,
    require_published_expert,
    resolve_starters,
)
from app.services.localized_text import DEFAULT_LOCALE, normalize_locale, resolve

router = APIRouter(tags=["experts"])


@router.get("/experts")
async def list_experts(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
) -> list[ExpertResponse]:
    """The published experts, in their ``sort_order``."""
    resolved_locale = normalize_locale(locale)
    experts = (
        await db.scalars(
            select(Expert)
            .where(Expert.status == ExpertStatus.PUBLISHED)
            .order_by(Expert.sort_order, Expert.id)
        )
    ).all()
    skills = await live_official_skills(db, (name for expert in experts for name in expert.skills))
    return [ExpertResponse(**_fields(expert, skills, resolved_locale)) for expert in experts]


@router.get("/experts/{expert_id}")
async def get_expert(
    expert_id: int,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
) -> ExpertDetailResponse:
    """One published expert, with its instructions."""
    expert = await require_published_expert(db, expert_id)
    skills = await live_official_skills(db, expert.skills)
    return ExpertDetailResponse(
        **_fields(expert, skills, normalize_locale(locale)),
        instructions=expert.instructions,
    )


def _fields(expert: Expert, skills: dict[str, Skill], locale: str) -> dict[str, object]:
    """What list and detail share, resolved for *locale*. Skills keep the
    expert's order; one no longer live is left out, and the expert reads as
    not ``ready``."""
    return {
        "id": expert.id,
        "name": expert.name,
        "display_name": resolve(expert.display_name, expert.display_name_i18n, locale),
        "title": resolve(expert.title, expert.title_i18n, locale),
        "description": resolve(expert.description, expert.description_i18n, locale),
        "icon": expert.icon,
        "skills": [
            ExpertSkill(
                name=skill.name,
                display_name=resolve(skill.display_name, skill.display_name_i18n, locale),
                icon=skill.icon,
            )
            for name in expert.skills
            if (skill := skills.get(name)) is not None
        ],
        "starters": resolve_starters(expert.starters_i18n, locale),
        "ready": is_ready(expert, skills),
        "search_text": _search_text(expert, skills),
    }


def _search_text(expert: Expert, skills: dict[str, Skill]) -> str:
    """The expert's name, title, description and skills' names, in every
    language."""
    texts = [
        *_every_language(expert.display_name, expert.display_name_i18n),
        *_every_language(expert.title, expert.title_i18n),
        *_every_language(expert.description, expert.description_i18n),
        *(
            text
            for name in expert.skills
            if (skill := skills.get(name)) is not None
            for text in _every_language(skill.display_name, skill.display_name_i18n)
        ),
    ]
    return " ".join(dict.fromkeys(text for text in texts if text))


def _every_language(default: str, i18n: dict[str, str] | None) -> list[str]:
    return [default, *(i18n or {}).values()]
