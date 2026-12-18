"""The minutes a save replaced, to have back.

Meeting keeps one version of a meeting's minutes, so saving over them —
an edit, or a new draft put in their place — would lose what was there.
Each save here keeps what it replaced, in all three languages, and
restoring puts it back: itself a save, so the minutes it replaces are kept
in turn, and restoring again undoes the restore. One is kept per meeting,
for the user who saved.
"""

import uuid
from collections.abc import Sequence
from typing import Literal

from sqlalchemy import delete, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.errors import MeetingChangedError, MeetingMinutesBackupNotFoundError
from app.integrations.meeting.records import Overviews
from app.models.meeting_minutes_backup import MeetingMinutesBackup
from app.schemas.meeting import MinutesBackup, MinutesLanguage
from app.schemas.meeting_library import MinutesLogo
from app.services.meeting import hosted, logos, minutes_branding
from app.services.meeting.context import MeetingContext


async def _lock_minutes(
    db: AsyncSession, user_id: int, remote_id: str, expected_logo: MinutesLogo | None
) -> tuple[uuid.UUID | None, str | None]:
    """Serialize both save and restore through commit, even before the first
    binding exists. Meeting's own edit lock ends at the remote read-back."""
    locked = await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"meeting_minutes:{user_id}:{remote_id}"},
    )
    if not locked:
        raise MeetingChangedError("Another minutes edit is in progress.")
    logo_id, alignment = await minutes_branding.read_binding(db, user_id, remote_id)
    current = (str(logo_id), alignment) if logo_id else None
    expected = (expected_logo.id, expected_logo.alignment) if expected_logo else None
    if current != expected:
        raise MeetingChangedError("The minutes logo changed since it was read.")
    return logo_id, alignment


async def save_minutes(
    ctx: MeetingContext,
    db: AsyncSession,
    remote_id: str,
    *,
    content: str,
    language: MinutesLanguage | None = None,
    revision: str,
    expected_logo: MinutesLogo | None = None,
    logo: MinutesLogo | None | Literal["keep"] = "keep",
) -> None:
    """Save ``content`` as the minutes — in ``language`` only, when given
    (:func:`hosted.save_minutes`) — keeping those it replaces. A text edit
    keeps the logo; a template supplies a replacement or clears it with
    ``None``. The caller commits."""
    old_logo_id, old_logo_alignment = await _lock_minutes(db, ctx.user_id, remote_id, expected_logo)
    new_logo_id: uuid.UUID | None = None
    new_logo_alignment: str | None = None
    if isinstance(logo, MinutesLogo):
        logo_row, resolved = await logos.resolve_and_retain(db, ctx.user_id, logo)
        new_logo_id = logo_row.id
        new_logo_alignment = resolved.alignment
    # Pictures the editor embedded. Before Meeting is written, so a missing
    # upload refuses the save instead of leaving a dead image in the minutes.
    await logos.retain_referenced(db, ctx.user_id, content)

    replaced = await hosted.save_minutes(
        ctx, remote_id, content=content, revision=revision, language=language
    )
    await _keep(
        db,
        ctx.user_id,
        remote_id,
        replaced,
        logo_id=old_logo_id,
        logo_alignment=old_logo_alignment,
    )
    if logo != "keep":
        await minutes_branding.set_binding(
            db,
            ctx.user_id,
            remote_id,
            logo_id=new_logo_id,
            logo_alignment=new_logo_alignment,
        )


async def restore(
    ctx: MeetingContext,
    db: AsyncSession,
    remote_id: str,
    *,
    revision: str,
    expected_logo: MinutesLogo | None = None,
) -> None:
    """Put back the minutes and header logo the user's last save replaced,
    keeping those it replaces in turn. The caller commits."""
    old_logo_id, old_logo_alignment = await _lock_minutes(db, ctx.user_id, remote_id, expected_logo)
    row = await db.get(MeetingMinutesBackup, (ctx.user_id, remote_id), populate_existing=True)
    if row is None:
        raise MeetingMinutesBackupNotFoundError("No minutes were replaced here to restore.")
    kept = Overviews(tc=row.tc, sc=row.sc, en=row.en)
    kept_logo_id, kept_logo_alignment = row.logo_id, row.logo_alignment
    replaced = await hosted.replace_minutes(ctx, remote_id, kept, revision=revision)
    await _keep(
        db,
        ctx.user_id,
        remote_id,
        replaced,
        logo_id=old_logo_id,
        logo_alignment=old_logo_alignment,
    )
    await minutes_branding.set_binding(
        db,
        ctx.user_id,
        remote_id,
        logo_id=kept_logo_id,
        logo_alignment=kept_logo_alignment,
    )


async def read_backup(db: AsyncSession, user_id: int, remote_id: str) -> MinutesBackup | None:
    """When the minutes the user's last save replaced were replaced, if
    there are any to restore."""
    row = await db.get(MeetingMinutesBackup, (user_id, remote_id))
    return MinutesBackup(replaced_at=row.replaced_at) if row else None


async def forget(db: AsyncSession, user_id: int, remote_ids: Sequence[str]) -> None:
    """Drop what was kept of meetings that are gone. The caller commits."""
    await db.execute(
        delete(MeetingMinutesBackup).where(
            MeetingMinutesBackup.user_id == user_id,
            MeetingMinutesBackup.meeting_id.in_(remote_ids),
        )
    )


async def _keep(
    db: AsyncSession,
    user_id: int,
    remote_id: str,
    minutes: Overviews,
    *,
    logo_id: uuid.UUID | None,
    logo_alignment: str | None,
) -> None:
    """Keep ``minutes`` (and their header logo) as the ones to restore —
    unless there were no minutes, when there is nothing to have back and
    what was kept before stays."""
    if not (minutes.tc or minutes.sc or minutes.en):
        return
    values = {
        "tc": minutes.tc,
        "sc": minutes.sc,
        "en": minutes.en,
        "logo_id": logo_id,
        "logo_alignment": logo_alignment,
        "replaced_at": func.now(),
    }
    await db.execute(
        insert(MeetingMinutesBackup)
        .values(user_id=user_id, meeting_id=remote_id, **values)
        .on_conflict_do_update(index_elements=["user_id", "meeting_id"], set_=values)
    )
