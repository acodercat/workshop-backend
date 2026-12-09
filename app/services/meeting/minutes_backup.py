"""The minutes a save replaced, to have back.

Meeting keeps one version of a meeting's minutes, so saving over them —
an edit, or a new draft put in their place — would lose what was there.
Each save here keeps what it replaced, in all three languages, and
restoring puts it back: itself a save, so the minutes it replaces are kept
in turn, and restoring again undoes the restore. One is kept per meeting,
for the user who saved.
"""

from collections.abc import Sequence

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.errors import MeetingMinutesBackupNotFoundError
from app.integrations.meeting.records import Overviews
from app.models.meeting_minutes_backup import MeetingMinutesBackup
from app.schemas.meeting import MinutesBackup, MinutesLanguage
from app.services.meeting import hosted
from app.services.meeting.context import MeetingContext


async def save_minutes(
    ctx: MeetingContext,
    db: AsyncSession,
    remote_id: str,
    *,
    content: str,
    language: MinutesLanguage | None = None,
    revision: str,
) -> None:
    """Save ``content`` as the minutes — in ``language`` only, when given
    (:func:`hosted.save_minutes`) — keeping those it replaces. The caller
    commits."""
    replaced = await hosted.save_minutes(
        ctx, remote_id, content=content, revision=revision, language=language
    )
    await _keep(db, ctx.user_id, remote_id, replaced)


async def restore(ctx: MeetingContext, db: AsyncSession, remote_id: str, *, revision: str) -> None:
    """Put back the minutes the user's last save replaced, keeping those it
    replaces in turn. The caller commits."""
    row = await db.get(MeetingMinutesBackup, (ctx.user_id, remote_id))
    if row is None:
        raise MeetingMinutesBackupNotFoundError("No minutes were replaced here to restore.")
    kept = Overviews(tc=row.tc, sc=row.sc, en=row.en)
    replaced = await hosted.replace_minutes(ctx, remote_id, kept, revision=revision)
    await _keep(db, ctx.user_id, remote_id, replaced)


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


async def _keep(db: AsyncSession, user_id: int, remote_id: str, minutes: Overviews) -> None:
    """Keep ``minutes`` as the ones to restore — unless there were none, when
    there is nothing to have back and what was kept before stays."""
    if not (minutes.tc or minutes.sc or minutes.en):
        return
    values = {"tc": minutes.tc, "sc": minutes.sc, "en": minutes.en, "replaced_at": func.now()}
    await db.execute(
        insert(MeetingMinutesBackup)
        .values(user_id=user_id, meeting_id=remote_id, **values)
        .on_conflict_do_update(index_elements=["user_id", "meeting_id"], set_=values)
    )
