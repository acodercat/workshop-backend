"""Meetings linked as being about the same matter.

A user links meetings under a name — a matter they follow from one meeting
to the next — and a meeting's page lists the matters it is in. What to link
is suggested from the meeting's topics, as its own text gives them
(:mod:`app.services.meeting.topic_matching`): each is looked for in the
minutes of the user's recent meetings, a page at a time, and a meeting that
says one is offered with the line that says it. The user confirms, under a
topic's name; nothing is linked on its own.

Meetings are Meeting's, so a matter names them by their remote ids and keeps
their titles and times as they were linked (updated when the user renames
one here). A matter of fewer than two meetings links nothing, and goes.
"""

import logging
from collections.abc import Sequence

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    MeetingMatterFullError,
    MeetingMatterNotFoundError,
    MeetingMatterSelfLinkError,
)
from app.integrations.meeting.meetings import PAGE_SIZE
from app.models.meeting_matter import MeetingMatter, MeetingMatterMember
from app.schemas.meeting import (
    MATTER_LIMIT,
    Matter,
    MatterLink,
    MatterList,
    MatterSuggestion,
    MatterSuggestions,
    MeetingLabel,
    MeetingRef,
    MeetingSummary,
    TopicMatch,
    to_hosted_id,
    to_remote_id,
)
from app.services.meeting import hosted, topics
from app.services.meeting.context import MeetingContext
from app.services.meeting.topic_matching import TopicSeed, identify_topics, match_topics

logger = logging.getLogger(__name__)

# How much of the user's list suggestions are looked for in: the newest
# pages of "my meetings", as Meeting lists them, read one per request.
SCAN_PAGES = 5


def suggest(
    seeds: Sequence[TopicSeed], candidates: Sequence[MeetingSummary], exclude: set[str]
) -> list[MatterSuggestion]:
    """The candidates about any of the topics, each with the topics found
    in it — leaving out the meetings in ``exclude`` (hosted ids) and those
    whose minutes are not written yet."""
    suggestions: list[MatterSuggestion] = []
    for candidate in candidates:
        if candidate.id in exclude or candidate.status != "complete":
            continue
        hits = match_topics(seeds, candidate.title, candidate.summary)
        if hits:
            suggestions.append(
                MatterSuggestion(
                    meeting=MeetingRef(id=candidate.id, title=candidate.title, time=candidate.time),
                    matches=[TopicMatch(topic=hit.topic, note=hit.note) for hit in hits],
                )
            )
    return suggestions


async def find_suggestions(
    ctx: MeetingContext, db: AsyncSession, remote_id: str, page: int
) -> MatterSuggestions:
    """Meetings to link to this one, from ``page`` of the user's recent
    meetings, by the topics this one's own text gives. Meetings already
    linked to it are left out."""
    record = await hosted.read(ctx, remote_id)
    analysis = await topics.read_topics(db, ctx.user_id, remote_id)
    overviews = record.overviews
    seeds = identify_topics(
        analysis.items if analysis else [],
        minutes=overviews.tc or overviews.sc or overviews.en,
        title=record.title,
        transcript=[segment.text for segment in record.transcript],
    )
    if not seeds:
        logger.info("matter suggestions: %s gives no topics", remote_id)
        return MatterSuggestions(items=[], scanned=0, next_page=None)
    linked = {
        meeting.id
        for matter in (await read_matters(db, ctx.user_id, remote_id)).items
        for meeting in matter.meetings
    }
    listed = await hosted.list_meetings(ctx, db, view="meetings", page=page)
    more = listed.page * PAGE_SIZE < listed.total and listed.page < SCAN_PAGES
    items = suggest(seeds, listed.items, linked | {to_hosted_id(remote_id)})
    # Counts only, never the text: enough to tell where nothing was found.
    logger.info(
        "matter suggestions: %s page %d — %d topics, %d of %d listed complete, %d suggested",
        remote_id,
        listed.page,
        len(seeds),
        sum(item.status == "complete" for item in listed.items),
        len(listed.items),
        len(items),
    )
    return MatterSuggestions(
        items=items, scanned=len(listed.items), next_page=listed.page + 1 if more else None
    )


async def read_matters(db: AsyncSession, user_id: int, remote_id: str) -> MatterList:
    """The user's matters the meeting is in, oldest first, each with all
    its meetings, earliest first."""
    rows = (
        await db.execute(
            select(MeetingMatter, MeetingMatterMember)
            .join(MeetingMatterMember, MeetingMatterMember.matter_id == MeetingMatter.id)
            .where(
                MeetingMatter.user_id == user_id,
                MeetingMatter.id.in_(
                    select(MeetingMatterMember.matter_id).where(
                        MeetingMatterMember.meeting_id == remote_id
                    )
                ),
            )
            .order_by(
                MeetingMatter.created_at,
                MeetingMatter.id,
                MeetingMatterMember.time.asc().nulls_last(),
                MeetingMatterMember.added_at,
            )
        )
    ).all()
    matters: dict[int, Matter] = {}
    for matter, member in rows:
        listed = matters.setdefault(
            matter.id, Matter(id=matter.id, title=matter.title, meetings=[])
        )
        listed.meetings.append(
            MeetingRef(id=to_hosted_id(member.meeting_id), title=member.title, time=member.time)
        )
    return MatterList(items=list(matters.values()))


async def link(db: AsyncSession, user_id: int, remote_id: str, body: MatterLink) -> None:
    """Link ``body.meetings`` to the meeting as the matter ``body.title``.
    The caller commits."""
    if any(to_remote_id(ref.id) == remote_id for ref in body.meetings):
        raise MeetingMatterSelfLinkError("The meetings to link list the meeting itself.")
    await db.execute(
        insert(MeetingMatter)
        .values(user_id=user_id, title=body.title)
        .on_conflict_do_nothing(constraint="uq_meeting_matter_user_title")
    )
    # Locked, so two links to one matter at once count each other's
    # meetings against the limit.
    matter_id = (
        await db.execute(
            select(MeetingMatter.id)
            .where(MeetingMatter.user_id == user_id, MeetingMatter.title == body.title)
            .with_for_update()
        )
    ).scalar_one()
    held: set[str] = set(
        (
            await db.execute(
                select(MeetingMatterMember.meeting_id).where(
                    MeetingMatterMember.matter_id == matter_id
                )
            )
        ).scalars()
    )
    labels: dict[str, MeetingLabel] = {to_remote_id(ref.id): ref for ref in body.meetings}
    labels[remote_id] = body.meeting
    joining = {remote: label for remote, label in labels.items() if remote not in held}
    if len(held) + len(joining) > MATTER_LIMIT:
        raise MeetingMatterFullError("The matter holds as many meetings as it may.")
    if joining:
        # The matter's row is locked, so no one else adds to it meanwhile.
        await db.execute(
            insert(MeetingMatterMember).values(
                [
                    {
                        "matter_id": matter_id,
                        "meeting_id": remote,
                        "title": label.title,
                        "time": label.time,
                    }
                    for remote, label in joining.items()
                ]
            )
        )


async def unlink(db: AsyncSession, user_id: int, remote_id: str, matter_id: int) -> None:
    """Take the meeting out of the user's matter. The caller commits."""
    removed = await db.execute(
        delete(MeetingMatterMember).where(
            MeetingMatterMember.matter_id == matter_id,
            MeetingMatterMember.meeting_id == remote_id,
            MeetingMatterMember.matter_id.in_(
                select(MeetingMatter.id).where(MeetingMatter.user_id == user_id)
            ),
        )
    )
    if removed.rowcount == 0:  # type: ignore[attr-defined]  # DELETE returns a CursorResult
        raise MeetingMatterNotFoundError("No such matter holds the meeting.")
    await _drop_unlinked(db, user_id)


async def forget(db: AsyncSession, user_id: int, remote_ids: Sequence[str]) -> None:
    """Take meetings that are gone out of the user's matters. The caller
    commits."""
    await db.execute(
        delete(MeetingMatterMember).where(
            MeetingMatterMember.meeting_id.in_(remote_ids),
            MeetingMatterMember.matter_id.in_(
                select(MeetingMatter.id).where(MeetingMatter.user_id == user_id)
            ),
        )
    )
    await _drop_unlinked(db, user_id)


async def rename(db: AsyncSession, user_id: int, remote_id: str, title: str) -> None:
    """Show the meeting under its new title in the user's matters. The
    caller commits."""
    await db.execute(
        update(MeetingMatterMember)
        .where(
            MeetingMatterMember.meeting_id == remote_id,
            MeetingMatterMember.matter_id.in_(
                select(MeetingMatter.id).where(MeetingMatter.user_id == user_id)
            ),
        )
        .values(title=title)
    )


async def _drop_unlinked(db: AsyncSession, user_id: int) -> None:
    """Drop the user's matters left with fewer than two meetings: they
    link nothing."""
    owned = select(MeetingMatter.id).where(MeetingMatter.user_id == user_id)
    linking = (
        select(MeetingMatterMember.matter_id)
        .where(MeetingMatterMember.matter_id.in_(owned))
        .group_by(MeetingMatterMember.matter_id)
        .having(func.count() >= 2)
    )
    await db.execute(
        delete(MeetingMatter).where(
            MeetingMatter.user_id == user_id, MeetingMatter.id.not_in(linking)
        )
    )
