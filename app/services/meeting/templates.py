"""Summary templates: the built-in ones, the user's own, and their default.

Built-ins ship with the code and are read-only; copying one is how a user
starts from it. Every write to a personal template is a compare-and-swap
on its ``version``, so two tabs editing one template cannot silently
overwrite each other. The caller commits.
"""

import uuid
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import MeetingTemplateChangedError, MeetingTemplateNotFoundError
from app.models.meeting_library import MeetingLibraryPreference, MeetingTemplate
from app.schemas.meeting_library import (
    NAME_MAX_CHARS,
    MinutesLanguage,
    SummaryTemplate,
    TemplateDraft,
    TemplateList,
    TemplateOptions,
    TemplateUpdate,
    TrashedTemplate,
)
from app.services.meeting import logos

DEFAULT_TEMPLATE_ID = "public-general"
DEFAULT_TEMPLATE_LOCALE = "zh-HK"


class _BuiltinTemplate(BaseModel):
    version: int
    locales: dict[str, TemplateDraft]

    def draft(self, locale: str) -> TemplateDraft:
        return self.locales.get(locale, self.locales[DEFAULT_TEMPLATE_LOCALE])


class _TemplateBundle(BaseModel):
    system_prompt: str
    builtin_templates: dict[str, _BuiltinTemplate]


@cache
def _bundled() -> _TemplateBundle:
    path = Path(__file__).parent / "data" / "summary_templates.json"
    return _TemplateBundle.model_validate_json(path.read_bytes())


def writing_prompt(language: MinutesLanguage) -> str:
    """Only server-owned text goes into the prompt, never template free text."""
    name, missing, anonymous = {
        "tc": ("繁体中文", "未明確", "一位與會者"),
        "sc": ("简体中文", "未明确", "一位与会者"),
        "en": ("英文", "Not specified", "a participant"),
    }[language]
    return _bundled().system_prompt.format(language=name, missing=missing, anonymous=anonymous)


def default_draft() -> TemplateDraft:
    """First minutes and untemplated drafts use Meeting's Traditional original."""
    return _bundled().builtin_templates[DEFAULT_TEMPLATE_ID].draft("zh-HK")


def _personal(row: MeetingTemplate, default_id: str) -> SummaryTemplate:
    return SummaryTemplate(
        id=str(row.id),
        scope="personal",
        version=row.version,
        title=row.title,
        description=row.description,
        sections=row.sections,
        options=TemplateOptions.model_validate(row.options),
        can_delete=True,
        is_default=str(row.id) == default_id,
    )


def _public(template_id: str, locale: str, default_id: str) -> SummaryTemplate:
    template = _bundled().builtin_templates[template_id]
    return SummaryTemplate(
        id=template_id,
        scope="public",
        version=template.version,
        can_delete=False,
        is_default=template_id == default_id,
        **template.draft(locale).model_dump(),
    )


async def _rows(db: AsyncSession, user_id: int) -> list[MeetingTemplate]:
    return list(
        (
            await db.execute(
                select(MeetingTemplate)
                .where(MeetingTemplate.user_id == user_id, MeetingTemplate.deleted_at.is_(None))
                # Most recently edited first: the one being worked on is on top.
                .order_by(MeetingTemplate.updated_at.desc(), MeetingTemplate.id)
            )
        ).scalars()
    )


async def _default_id(db: AsyncSession, user_id: int, rows: list[MeetingTemplate]) -> str:
    """The user's default, if it still exists; else the fallback."""
    chosen = (
        await db.execute(
            select(MeetingLibraryPreference.default_template_id).where(
                MeetingLibraryPreference.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    if chosen and (
        chosen in _bundled().builtin_templates or any(str(row.id) == chosen for row in rows)
    ):
        return chosen
    return DEFAULT_TEMPLATE_ID


async def list_templates(
    db: AsyncSession, user_id: int, locale: str = DEFAULT_TEMPLATE_LOCALE
) -> TemplateList:
    rows = await _rows(db, user_id)
    default_id = await _default_id(db, user_id, rows)
    return TemplateList(
        personal=[_personal(row, default_id) for row in rows],
        public=[_public(key, locale, default_id) for key in _bundled().builtin_templates],
    )


async def _owned(
    db: AsyncSession, user_id: int, template_id: str, *, for_update: bool = False
) -> MeetingTemplate:
    return await _by_id(db, user_id, template_id, trashed=False, for_update=for_update)


async def _trashed(
    db: AsyncSession, user_id: int, template_id: str, *, for_update: bool = False
) -> MeetingTemplate:
    return await _by_id(db, user_id, template_id, trashed=True, for_update=for_update)


async def _by_id(
    db: AsyncSession,
    user_id: int,
    template_id: str,
    *,
    trashed: bool,
    for_update: bool = False,
) -> MeetingTemplate:
    try:
        key = uuid.UUID(template_id)
    except ValueError:
        raise MeetingTemplateNotFoundError("No such template.") from None
    deleted = (
        MeetingTemplate.deleted_at.is_not(None) if trashed else MeetingTemplate.deleted_at.is_(None)
    )
    query = select(MeetingTemplate).where(
        MeetingTemplate.id == key,
        MeetingTemplate.user_id == user_id,
        deleted,
    )
    if for_update:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise MeetingTemplateNotFoundError("No such template.")
    return row


def _columns(draft: TemplateDraft) -> dict[str, Any]:
    return {
        "title": draft.title,
        "description": draft.description,
        "sections": list(draft.sections),
        "options": draft.options.model_dump(exclude_none=True),
    }


async def _view(db: AsyncSession, user_id: int, row: MeetingTemplate) -> SummaryTemplate:
    return _personal(row, await _default_id(db, user_id, [row]))


async def _resolved_draft(db: AsyncSession, user_id: int, draft: TemplateDraft) -> TemplateDraft:
    if draft.options.logo is None:
        return draft
    _, resolved = await logos.resolve_and_retain(db, user_id, draft.options.logo)
    return draft.model_copy(update={"options": draft.options.model_copy(update={"logo": resolved})})


async def create(db: AsyncSession, user_id: int, draft: TemplateDraft) -> SummaryTemplate:
    resolved = await _resolved_draft(db, user_id, draft)
    row = MeetingTemplate(user_id=user_id, version=1, **_columns(resolved))
    db.add(row)
    await db.flush()
    return await _view(db, user_id, row)


async def update_template(
    db: AsyncSession, user_id: int, template_id: str, body: TemplateUpdate
) -> SummaryTemplate:
    row = await _owned(db, user_id, template_id, for_update=True)
    if row.version != body.expected_version:
        raise MeetingTemplateChangedError("The template changed since it was read.")
    resolved = await _resolved_draft(db, user_id, body)
    for key, value in _columns(resolved).items():
        setattr(row, key, value)
    row.version += 1
    row.updated_at = datetime.now(UTC)
    await db.flush()
    return await _view(db, user_id, row)


async def copy(
    db: AsyncSession, user_id: int, template_id: str, locale: str = DEFAULT_TEMPLATE_LOCALE
) -> SummaryTemplate:
    """Copy a personal or built-in template into a new personal one."""
    builtin = _bundled().builtin_templates.get(template_id)
    if builtin is not None:
        source = builtin.draft(locale)
    else:
        row = await _owned(db, user_id, template_id)
        source = TemplateDraft.model_validate(
            {
                "title": row.title,
                "description": row.description,
                "sections": row.sections,
                "options": row.options,
            }
        )
    taken = set(
        await db.scalars(
            select(MeetingTemplate.title).where(
                MeetingTemplate.user_id == user_id, MeetingTemplate.deleted_at.is_(None)
            )
        )
    )
    return await create(
        db, user_id, source.model_copy(update={"title": copy_title(source.title, taken)})
    )


def copy_title(title: str, taken: set[str]) -> str:
    """The title a copy of ``title`` gets: the same one while the user has no
    template by it, else the first of ``title (2)``, ``title (3)``, … they
    have not — so two copies of one template are told apart on the page."""
    if title not in taken:
        return title
    number = 2
    while True:
        suffix = f" ({number})"
        candidate = title[: NAME_MAX_CHARS - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
        number += 1


async def remove(db: AsyncSession, user_id: int, template_id: str) -> None:
    """Move a personal template to the recycle bin. The default, if this was
    it, falls back to the built-in one."""
    row = await _owned(db, user_id, template_id, for_update=True)
    row.deleted_at = datetime.now(UTC)
    # Deleting the default leaves the fallback in its place.
    await db.execute(
        update(MeetingLibraryPreference)
        .where(
            MeetingLibraryPreference.user_id == user_id,
            MeetingLibraryPreference.default_template_id == str(row.id),
        )
        .values(default_template_id=None)
    )
    await db.flush()


async def list_trashed(db: AsyncSession, user_id: int) -> list[TrashedTemplate]:
    """The user's templates in the recycle bin, most recently deleted first."""
    rows = (
        await db.execute(
            select(MeetingTemplate)
            .where(MeetingTemplate.user_id == user_id, MeetingTemplate.deleted_at.is_not(None))
            .order_by(MeetingTemplate.deleted_at.desc(), MeetingTemplate.id)
        )
    ).scalars()
    return [_trashed_template(row) for row in rows]


async def restore(db: AsyncSession, user_id: int, template_id: str) -> SummaryTemplate:
    """Put a trashed template back. It does not become the default again."""
    row = await _trashed(db, user_id, template_id, for_update=True)
    row.deleted_at = None
    row.updated_at = datetime.now(UTC)
    await db.flush()
    return await _view(db, user_id, row)


async def purge(db: AsyncSession, user_id: int, template_id: str) -> None:
    """Delete a trashed template for good."""
    await db.delete(await _trashed(db, user_id, template_id, for_update=True))
    await db.flush()


def _trashed_template(row: MeetingTemplate) -> TrashedTemplate:
    assert row.deleted_at is not None
    return TrashedTemplate(
        id=str(row.id),
        title=row.title,
        description=row.description,
        deleted_at=row.deleted_at,
    )


async def set_default(
    db: AsyncSession, user_id: int, template_id: str, locale: str = DEFAULT_TEMPLATE_LOCALE
) -> SummaryTemplate:
    if template_id in _bundled().builtin_templates:
        await _save_default(db, user_id, template_id)
        return _public(template_id, locale, template_id)
    personal = await _owned(db, user_id, template_id)
    await _save_default(db, user_id, template_id)
    return _personal(personal, template_id)


async def _save_default(db: AsyncSession, user_id: int, template_id: str) -> None:
    await db.execute(
        insert(MeetingLibraryPreference)
        .values(user_id=user_id, default_template_id=template_id)
        .on_conflict_do_update(
            index_elements=[MeetingLibraryPreference.user_id],
            set_={"default_template_id": template_id},
        )
    )
