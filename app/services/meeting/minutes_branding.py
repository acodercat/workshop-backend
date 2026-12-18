"""Per-meeting minutes header branding: reading, setting and forgetting
(:class:`MeetingMinutesBranding`)."""

import uuid
from collections.abc import Sequence
from typing import cast

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.models.meeting_library import MeetingLogo
from app.models.meeting_minutes_branding import MeetingMinutesBranding
from app.schemas.meeting_library import LogoAlignment, MinutesLogo
from app.services.meeting import logos


def _alignment(raw: str | None) -> LogoAlignment:
    if raw in ("left", "center", "right"):
        return cast(LogoAlignment, raw)
    return "left"


async def read_logo(db: AsyncSession, user_id: int, remote_id: str) -> MinutesLogo | None:
    """The header logo bound to ``remote_id`` for ``user_id``, if any."""
    row = (
        await db.execute(
            select(MeetingLogo, MeetingMinutesBranding.logo_alignment)
            .join(
                MeetingMinutesBranding,
                MeetingMinutesBranding.logo_id == MeetingLogo.id,
            )
            .where(
                MeetingMinutesBranding.user_id == user_id,
                MeetingMinutesBranding.meeting_id == remote_id,
                MeetingLogo.user_id == user_id,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    logo_row, alignment = row
    return logos.to_schema(logo_row, _alignment(alignment))


async def read_binding(
    db: AsyncSession, user_id: int, remote_id: str
) -> tuple[uuid.UUID | None, str | None]:
    """Read the latest binding after taking the minutes transaction lock."""
    row = await db.get(MeetingMinutesBranding, (user_id, remote_id), populate_existing=True)
    if row is None or row.logo_id is None:
        return None, None
    return row.logo_id, row.logo_alignment


async def set_binding(
    db: AsyncSession,
    user_id: int,
    remote_id: str,
    *,
    logo_id: uuid.UUID | None,
    logo_alignment: str | None,
) -> None:
    """Write or clear the meeting's header logo binding. The caller commits."""
    if logo_id is None:
        await forget(db, user_id, [remote_id])
        return
    alignment = _alignment(logo_alignment)
    values = {"logo_id": logo_id, "logo_alignment": alignment, "updated_at": func.now()}
    await db.execute(
        insert(MeetingMinutesBranding)
        .values(user_id=user_id, meeting_id=remote_id, **values)
        .on_conflict_do_update(index_elements=["user_id", "meeting_id"], set_=values)
    )


async def forget(db: AsyncSession, user_id: int, remote_ids: Sequence[str]) -> None:
    """Drop header logo bindings for meetings that were permanently deleted.
    The caller commits."""
    if not remote_ids:
        return
    await db.execute(
        delete(MeetingMinutesBranding).where(
            MeetingMinutesBranding.user_id == user_id,
            MeetingMinutesBranding.meeting_id.in_(remote_ids),
        )
    )
