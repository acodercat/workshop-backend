"""Meetings hosted by the Meeting service, read and edited as the user.

Meeting is the record of truth for these: nothing about them is stored
here but whether the user's library holds one, which the library's own
files say, and the favorite a trashed one had (:mod:`trash_favorite`).
Every read goes to Meeting, and every edit is a compare-and-swap against
the record's *revision* — a fingerprint of the fields an edit can
touch — followed by a read-back that confirms the change landed. Meeting
has no conditional write of its own, so the check-then-write is guarded by
a short lock per meeting to keep two of our own requests from interleaving
(an edit made in Meeting's own app in that window is still possible, and
is what the read-back is for).
"""

import math
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    MeetingChangedError,
    MeetingNotEditableError,
    MeetingSaveUnconfirmedError,
    TranscriptEditUnsafeError,
)
from app.integrations.meeting.meetings import PAGE_SIZE, ListFilter
from app.integrations.meeting.records import MeetingListing, MeetingRecord, Overviews
from app.schemas.meeting import (
    HostedRecord,
    MeetingDetail,
    MeetingPage,
    MeetingSummary,
    MeetingView,
    MinutesLanguage,
    MinutesVariants,
    TranscriptLine,
    to_hosted_id,
    to_remote_id,
)
from app.schemas.meeting_library import MinutesLogo
from app.services.library import files as library_files
from app.services.meeting import minutes_branding, trash_favorite
from app.services.meeting.context import MeetingContext, meeting_errors
from app.services.redis import LockHeld, short_lock
from config import settings

_FILTERS: dict[MeetingView, ListFilter] = {
    "meetings": "all",
    "favorites": "favorites",
    "recycleBin": "trash",
}
# Long enough to cover a read, a write and a read-back at Meeting's
# ordinary timeout, with a margin; short enough that a crashed request does
# not lock the record out for long.
_EDIT_LOCK_SECONDS = math.ceil(3 * settings.meeting_request_timeout_seconds) + 15


def _variants(overviews: Overviews) -> MinutesVariants:
    return MinutesVariants(tc=overviews.tc, sc=overviews.sc, en=overviews.en)


def _summary(listing: MeetingListing, *, saved_to_library: bool) -> MeetingSummary:
    return MeetingSummary(
        id=to_hosted_id(listing.meeting_id),
        title=listing.title,
        time=listing.time,
        summary=listing.summary,
        summaries=_variants(listing.summaries),
        status=listing.status,
        favorite=listing.favorite,
        trashed=listing.trashed,
        saved_to_library=saved_to_library,
    )


def _detail(
    record: MeetingRecord,
    *,
    saved_to_library: bool,
    minutes_logo: MinutesLogo | None = None,
) -> MeetingDetail:
    overviews = record.overviews
    return MeetingDetail(
        **{
            **_summary(record, saved_to_library=saved_to_library).model_dump(),
            "summary": overviews.tc or overviews.en or overviews.sc,
        },
        transcript=[
            TranscriptLine(
                speaker=segment.speaker,
                text=segment.text,
                translation=segment.translation,
                start_ms=segment.start_ms,
            )
            for segment in record.transcript
        ],
        remote=HostedRecord(
            overviews=_variants(overviews),
            revision=record.revision,
            editable=record.editable,
        ),
        minutes_logo=minutes_logo,
    )


async def list_meetings(
    ctx: MeetingContext, db: AsyncSession, *, view: MeetingView, page: int
) -> MeetingPage:
    """One page of the user's meetings. A page past the end answers with
    the last page, so a deletion that shortens the list does not strand
    the client on an empty one."""
    async with meeting_errors(ctx):
        listed = await ctx.meetings.list_page(ctx.actor, which=_FILTERS[view], page_index=page - 1)
    last = max(1, math.ceil(listed.total / PAGE_SIZE))
    if page > last and listed.total > 0:
        return await list_meetings(ctx, db, view=view, page=last)
    saved = await library_files.saved_meetings(
        db, ctx.user_id, [item.meeting_id for item in listed.items]
    )
    return MeetingPage(
        items=[_summary(item, saved_to_library=item.meeting_id in saved) for item in listed.items],
        total=listed.total,
        page=min(last, page),
    )


async def read(ctx: MeetingContext, remote_id: str) -> MeetingRecord:
    async with meeting_errors(ctx):
        return await ctx.meetings.info(ctx.actor, remote_id)


async def meeting_detail(ctx: MeetingContext, db: AsyncSession, remote_id: str) -> MeetingDetail:
    record = await read(ctx, remote_id)
    saved = await library_files.saved_meetings(db, ctx.user_id, [remote_id])
    minutes_logo = await minutes_branding.read_logo(db, ctx.user_id, remote_id)
    return _detail(record, saved_to_library=remote_id in saved, minutes_logo=minutes_logo)


async def set_favorite(
    ctx: MeetingContext, db: AsyncSession, remote_id: str, enabled: bool
) -> None:
    async with meeting_errors(ctx):
        await ctx.meetings.set_favorite(ctx.actor, remote_id, enabled)
    # Taken off by hand, including from the bin, so restore does not put it back.
    if not enabled:
        await trash_favorite.forget(db, ctx.user_id, [remote_id])


async def set_trashed(ctx: MeetingContext, db: AsyncSession, remote_id: str, enabled: bool) -> None:
    """Move the meeting into or out of the recycle bin.

    A trashed meeting stays in Meeting's favorites list, so a favorite is
    taken off on the way in and put back on the way out. The caller commits.
    """
    if enabled:
        favorited = (await read(ctx, remote_id)).favorite
        async with meeting_errors(ctx):
            await ctx.meetings.set_trash(ctx.actor, remote_id, True)
            if favorited:
                await ctx.meetings.set_favorite(ctx.actor, remote_id, False)
        # The row follows Meeting, so a refused trash leaves nothing to restore.
        if favorited:
            await trash_favorite.keep(db, ctx.user_id, remote_id)
        else:
            await trash_favorite.forget(db, ctx.user_id, [remote_id])
        return
    favorited = await trash_favorite.kept(db, ctx.user_id, remote_id)
    async with meeting_errors(ctx):
        await ctx.meetings.set_trash(ctx.actor, remote_id, False)
        if favorited:
            await ctx.meetings.set_favorite(ctx.actor, remote_id, True)
    if favorited:
        await trash_favorite.forget(db, ctx.user_id, [remote_id])


async def delete_from_recycle_bin(
    ctx: MeetingContext, db: AsyncSession, *, ids: list[str], page: int
) -> AsyncIterator[str]:
    """Permanently delete meetings the user picked from the recycle bin,
    yielding each one's remote id as it goes.

    Every id must still be on the page it was picked from and still in the
    bin — the list may have changed since — or nothing is deleted. Meeting
    deletes one meeting per call and has no batch, so a failure part-way
    leaves the earlier ones deleted: what was yielded before the error is
    what is gone.
    """
    trash = await list_meetings(ctx, db, view="recycleBin", page=page)
    in_bin = {item.id for item in trash.items if item.trashed}
    if not set(ids) <= in_bin:
        raise MeetingChangedError("The recycle bin changed; reload and select again.")
    async with meeting_errors(ctx):
        for meeting_id in ids:
            remote_id = to_remote_id(meeting_id)
            await ctx.meetings.delete(ctx.actor, remote_id)
            yield remote_id


async def audio_url(ctx: MeetingContext, remote_id: str) -> str:
    """A signed link to the meeting's recording, or ``""`` if it has none."""
    async with meeting_errors(ctx):
        return await ctx.meetings.audio_url(ctx.actor, remote_id)


@asynccontextmanager
async def _editing(
    ctx: MeetingContext, remote_id: str, revision: str
) -> AsyncIterator[MeetingRecord]:
    """Hold the record's edit lock and check it is still at ``revision``."""
    try:
        async with short_lock(
            ctx.redis, f"meeting_edit:{ctx.user_id}:{remote_id}", ttl_seconds=_EDIT_LOCK_SECONDS
        ):
            current = await read(ctx, remote_id)
            if current.revision != revision:
                raise MeetingChangedError("The meeting changed since it was read.")
            yield current
    except LockHeld:
        raise MeetingChangedError("Another edit of this meeting is in progress.") from None


def _require_editable(record: MeetingRecord) -> None:
    if not record.editable:
        raise MeetingNotEditableError("This meeting has no transcript record yet.")


async def rename(ctx: MeetingContext, remote_id: str, *, title: str, revision: str) -> None:
    async with _editing(ctx, remote_id, revision) as current:
        async with meeting_errors(ctx):
            await ctx.meetings.rename(ctx.actor, current, title)
        saved = await read(ctx, remote_id)
    if saved.title != title:
        raise MeetingSaveUnconfirmedError("Meeting did not confirm the new title.")


async def save_minutes(
    ctx: MeetingContext,
    remote_id: str,
    *,
    content: str,
    revision: str,
    language: MinutesLanguage | None = None,
) -> Overviews:
    """Replace the minutes, answering those replaced.

    Without ``language`` they are the minutes themselves: saved as the
    Traditional overview, the other languages cleared, because they were
    translations of the minutes being replaced and would now say something
    else. With it, only that language's are replaced — a translation
    stored, or edited — and the others kept.
    """
    if language is None:
        minutes = Overviews(tc=content, sc="", en="")
    else:
        # At another revision than ``revision``, replace_minutes refuses.
        minutes = replace((await read(ctx, remote_id)).overviews, **{language: content})
    return await replace_minutes(ctx, remote_id, minutes, revision=revision)


async def replace_minutes(
    ctx: MeetingContext, remote_id: str, minutes: Overviews, *, revision: str
) -> Overviews:
    """Replace the minutes in all three languages, answering those
    replaced."""
    async with _editing(ctx, remote_id, revision) as current:
        _require_editable(current)
        async with meeting_errors(ctx):
            await ctx.meetings.update_recognition(ctx.actor, current, overviews=minutes)
        saved = await read(ctx, remote_id)
    if saved.overviews != minutes:
        raise MeetingSaveUnconfirmedError("Meeting did not confirm the new minutes.")
    return current.overviews


async def save_transcript_line(
    ctx: MeetingContext,
    remote_id: str,
    *,
    index: int,
    content: str,
    speaker_name: str,
    rename_speaker: bool = False,
    revision: str,
) -> None:
    """Replace one transcript line; with ``rename_speaker``, its speaker is
    renamed on every line of theirs, in the same write."""
    async with _editing(ctx, remote_id, revision) as current:
        _require_editable(current)
        if index >= len(current.transcript):
            raise TranscriptEditUnsafeError("The transcript has no such line.")
        speaker = current.transcript[index].speaker
        renamed = [
            position
            for position, line in enumerate(current.transcript)
            if position == index or (rename_speaker and line.speaker == speaker)
        ]
        async with meeting_errors(ctx):
            await ctx.meetings.update_transcript_line(
                ctx.actor,
                current,
                index=index,
                content=content,
                speaker_name=speaker_name,
                rename_speaker=rename_speaker,
            )
        saved = await read(ctx, remote_id)
    if (
        len(saved.transcript) != len(current.transcript)
        or saved.transcript[index].text != content
        or any(saved.transcript[position].speaker != speaker_name for position in renamed)
    ):
        raise MeetingSaveUnconfirmedError("Meeting did not confirm the transcript change.")


async def save_transcript_text(
    ctx: MeetingContext, remote_id: str, contents: Mapping[int, str], *, revision: str
) -> None:
    """Replace the text of transcript lines, by index — each a line of the
    transcript at ``revision`` — keeping their speakers."""
    async with _editing(ctx, remote_id, revision) as current:
        _require_editable(current)
        async with meeting_errors(ctx):
            await ctx.meetings.update_transcript_text(ctx.actor, current, contents)
        saved = await read(ctx, remote_id)
    if len(saved.transcript) != len(current.transcript) or any(
        saved.transcript[index].text != content for index, content in contents.items()
    ):
        raise MeetingSaveUnconfirmedError("Meeting did not confirm the transcript change.")
