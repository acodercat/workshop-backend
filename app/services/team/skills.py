"""A team's skills: members put their own forward, admins review them.

A member submits one of their own skills (``CUSTOM``, live): its bundle is
copied into the team's part of storage and its listing onto a
``team_skill_submission`` (``app/models/team_skill_submission.py``), so what
is reviewed is what the team would get. A member's submission waits for an
admin; an admin's or owner's is approved as it is made. Approving puts the
copy up as the team's skill of that name (``skill.origin = TEAM``) — in place
of the one it had, so members keep their switches. Rejecting keeps the
submission, with the reviewer's note, for its author. Withdrawing deletes it
and its copy. An admin takes a team skill down by retiring it; the next
approval of its name puts it back up.

A copy is owned by its submission: an approved one's is the team skill's
bundle, and stays in storage after a newer approval replaces it, as a
platform bundle does — a turn may have pinned it.

Every change here runs on a team row the endpoint has locked ``FOR
UPDATE``, which is what makes the pending cap exact and two reviews of one
submission take turns. Nothing here commits; the caller owns the
transaction.
"""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    SkillNotFoundError,
    TeamPermissionError,
    TeamSkillChangedError,
    TeamSkillNotFoundError,
    TeamSkillPendingError,
    TeamSkillSubmissionLimitError,
    TeamSkillSubmissionNotFoundError,
    TeamSkillSubmissionSettledError,
)
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole
from app.models.team_skill_submission import TeamSkillSubmission, TeamSkillSubmissionStatus
from app.models.user import User
from app.schemas.team import TeamSkillSubmissionResponse
from app.services import file_storage
from app.services.file_storage import SKILL_POLICY
from app.services.team.access import team_ids_of

logger = logging.getLogger(__name__)

# How many submissions may wait in one team. Each holds a copy of a bundle,
# so this bounds the storage one member can fill before anyone reviews.
MAX_PENDING_PER_TEAM = 50

# Pending submissions in the author's active teams are exempt from the history limit.
_LIST_LIMIT = 100


async def submit(
    db: AsyncSession,
    member: TeamMember,
    skill_id: int,
    *,
    source_version: str | None = None,
    replace_version: str | None = None,
) -> TeamSkillSubmission:
    """Put ``skill_id``, one of the member's own live skills, forward for
    their team — approved at once when they are an admin.

    Raises:
        SkillNotFoundError: not the member's own live skill.
        TeamSkillPendingError: a submission of that name waits already.
        TeamSkillSubmissionLimitError: the team has its fill of waiting ones.
    """
    skill = await db.scalar(
        select(Skill).where(
            Skill.id == skill_id,
            Skill.user_id == member.user_id,
            Skill.status == SkillStatus.PUBLISHED,
        )
    )
    if skill is None:
        raise SkillNotFoundError("Skill not found.")
    if source_version is not None and skill.version != source_version:
        raise TeamSkillChangedError("The submitted skill has changed.")
    if await _pending_named(db, member.team_id, skill.name):
        raise TeamSkillPendingError(f"A submission of {skill.name!r} waits for review.")
    pending = await db.scalar(
        select(func.count())
        .select_from(TeamSkillSubmission)
        .where(
            TeamSkillSubmission.team_id == member.team_id,
            TeamSkillSubmission.status == TeamSkillSubmissionStatus.PENDING,
        )
    )
    if (pending or 0) >= MAX_PENDING_PER_TEAM:
        raise TeamSkillSubmissionLimitError(MAX_PENDING_PER_TEAM)

    extension = os.path.splitext(skill.bundle_key)[1]
    bundle_key = (
        f"{SKILL_POLICY.key_prefix}/teams/{member.team_id}/{uuid.uuid4()}/{skill.name}{extension}"
    )
    await asyncio.to_thread(file_storage.copy, SKILL_POLICY, skill.bundle_key, bundle_key)
    submission = TeamSkillSubmission(
        team_id=member.team_id,
        submitted_by=member.user_id,
        name=skill.name,
        display_name=skill.display_name,
        description=skill.description,
        icon=skill.icon,
        bundle_key=bundle_key,
        bundle_size=skill.bundle_size,
        status=TeamSkillSubmissionStatus.PENDING,
    )
    db.add(submission)
    try:
        await db.flush()
        if member.role.allows(TeamRole.ADMIN):
            await approve(db, member, submission, replace_version=replace_version)
    except BaseException:
        await asyncio.to_thread(discard_bundle, bundle_key)
        raise
    return submission


async def approve(
    db: AsyncSession,
    reviewer: TeamMember,
    submission: TeamSkillSubmission,
    *,
    replace_version: str | None = None,
) -> Skill:
    """Put the submission up as the team's skill of its name, replacing the
    one it had in place."""
    _require_pending(submission)
    skill = await db.scalar(
        select(Skill).where(Skill.team_id == submission.team_id, Skill.name == submission.name)
    )
    current = skill.version if skill is not None and skill.status == SkillStatus.PUBLISHED else None
    if current != replace_version:
        raise TeamSkillChangedError("Confirm the current version before replacing it.")
    if skill is None:
        skill = Skill(team_id=submission.team_id, origin=SkillOrigin.TEAM, name=submission.name)
        db.add(skill)
    skill.display_name = submission.display_name
    skill.display_name_i18n = None
    skill.description = submission.description
    skill.description_i18n = None
    skill.icon = submission.icon
    skill.bundle_key = submission.bundle_key
    skill.bundle_size = submission.bundle_size
    skill.status = SkillStatus.PUBLISHED
    _settle(submission, TeamSkillSubmissionStatus.APPROVED, reviewer)
    await db.flush()
    return skill


def reject(reviewer: TeamMember, submission: TeamSkillSubmission, note: str) -> None:
    """Turn the submission down, telling its author why."""
    _require_pending(submission)
    _settle(submission, TeamSkillSubmissionStatus.REJECTED, reviewer)
    submission.review_note = note


async def withdraw(db: AsyncSession, member: TeamMember, submission: TeamSkillSubmission) -> str:
    """Delete one of the member's own waiting submissions — an admin sees
    every one, but withdraws only theirs. Returns its copy's key, for the
    caller to :func:`discard_bundle` once the deletion has committed."""
    if submission.submitted_by != member.user_id:
        raise TeamPermissionError("Only its author withdraws a submission.")
    _require_pending(submission)
    await db.delete(submission)
    return submission.bundle_key


async def retire(db: AsyncSession, team_id: uuid.UUID, skill_id: int, version: str) -> None:
    """Take a team skill down. Turns that picked it keep the bundle they
    pinned; new picks no longer find it."""
    skill = await db.scalar(
        select(Skill).where(
            Skill.id == skill_id,
            Skill.team_id == team_id,
            Skill.status == SkillStatus.PUBLISHED,
        )
    )
    if skill is None:
        raise TeamSkillNotFoundError("Team skill not found.")
    if skill.version != version:
        raise TeamSkillChangedError("Confirm the current version before retiring it.")
    skill.status = SkillStatus.RETIRED


async def get_submission(
    db: AsyncSession, member: TeamMember, submission_id: int
) -> TeamSkillSubmission:
    """A submission in the member's team they may see: any, for an admin;
    their own, for anyone else."""
    query = select(TeamSkillSubmission).where(
        TeamSkillSubmission.id == submission_id,
        TeamSkillSubmission.team_id == member.team_id,
    )
    if not member.role.allows(TeamRole.ADMIN):
        query = query.where(TeamSkillSubmission.submitted_by == member.user_id)
    submission = await db.scalar(query)
    if submission is None:
        raise TeamSkillSubmissionNotFoundError("Submission not found.")
    return submission


async def list_of_team(
    db: AsyncSession,
    team: Team,
    user_id: int,
    status: TeamSkillSubmissionStatus | None,
) -> list[TeamSkillSubmissionResponse]:
    """The team's submissions, newest first — for its admins."""
    query = (
        select(TeamSkillSubmission, User.name)
        .join(User, User.id == TeamSkillSubmission.submitted_by)
        .where(TeamSkillSubmission.team_id == team.id)
        .order_by(TeamSkillSubmission.created_at.desc(), TeamSkillSubmission.id.desc())
        .limit(_LIST_LIMIT)
    )
    if status is not None:
        query = query.where(TeamSkillSubmission.status == status)
    rows = await db.execute(query)
    return [
        TeamSkillSubmissionResponse.of(
            submission, team_name=team.name, submitter_name=submitter, user_id=user_id
        )
        for submission, submitter in rows.tuples()
    ]


async def list_of_user(db: AsyncSession, user: User) -> list[TeamSkillSubmissionResponse]:
    """Recent and pending submissions in active teams. Archiving freezes withdrawals."""
    mine = (
        select(TeamSkillSubmission, Team.name)
        .join(Team, Team.id == TeamSkillSubmission.team_id)
        .where(
            TeamSkillSubmission.submitted_by == user.id,
            TeamSkillSubmission.team_id.in_(team_ids_of(user.id)),
        )
        .order_by(TeamSkillSubmission.created_at.desc(), TeamSkillSubmission.id.desc())
    )
    recent = mine.with_only_columns(TeamSkillSubmission.id).limit(_LIST_LIMIT)
    rows = await db.execute(
        mine.where(
            (TeamSkillSubmission.status == TeamSkillSubmissionStatus.PENDING)
            | TeamSkillSubmission.id.in_(recent)
        )
    )
    return [
        TeamSkillSubmissionResponse.of(
            submission, team_name=team_name, submitter_name=user.name, user_id=user.id
        )
        for submission, team_name in rows.tuples()
    ]


def discard_bundle(bundle_key: str) -> None:
    """Delete a copy nothing will use, best effort: a leftover costs only
    storage."""
    try:
        file_storage.delete(SKILL_POLICY, bundle_key)
    except Exception:
        logger.warning("team skill: could not delete %s", bundle_key, exc_info=True)


async def _pending_named(db: AsyncSession, team_id: uuid.UUID, name: str) -> bool:
    found = await db.scalar(
        select(TeamSkillSubmission.id).where(
            TeamSkillSubmission.team_id == team_id,
            TeamSkillSubmission.name == name,
            TeamSkillSubmission.status == TeamSkillSubmissionStatus.PENDING,
        )
    )
    return found is not None


def _require_pending(submission: TeamSkillSubmission) -> None:
    if submission.status is not TeamSkillSubmissionStatus.PENDING:
        raise TeamSkillSubmissionSettledError("The submission was reviewed already.")


def _settle(
    submission: TeamSkillSubmission,
    status: TeamSkillSubmissionStatus,
    reviewer: TeamMember,
) -> None:
    submission.status = status
    submission.reviewed_by = reviewer.user_id
    submission.reviewed_at = datetime.now(UTC)
