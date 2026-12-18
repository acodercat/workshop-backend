"""A team's skills: submitting one, reviewing submissions, taking one down.

Any member submits one of their own skills; an admin's is approved as it is
made, anyone else's waits for an admin to approve or reject it. Its author
may withdraw it while it waits. Members see and pick the team's skills
through ``/skills`` like any other (``app/services/skill_visibility.py``).
The rules live in :mod:`app.services.team.skills`; every write locks the
team first.
"""

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.models.team_member import TeamRole
from app.models.team_skill_submission import TeamSkillSubmission, TeamSkillSubmissionStatus
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.file import DownloadUrlResponse
from app.schemas.team import (
    TeamSkillApproval,
    TeamSkillReject,
    TeamSkillSubmissionResponse,
    TeamSkillSubmit,
)
from app.services.skill_download import skill_download_url
from app.services.team import access as team_access, skills as team_skills

router = APIRouter(tags=["teams"])


@router.post("/teams/{team_id}/skill-submissions", status_code=status.HTTP_201_CREATED)
# Each submission copies a bundle; the skill upload's limit.
@limiter.limit("30/minute")
async def submit_team_skill(
    request: Request,
    team_id: uuid.UUID,
    body: TeamSkillSubmit,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamSkillSubmissionResponse:
    """Put one of the caller's own skills forward for the team. An admin's
    comes back ``APPROVED``, the team's skill already; anyone else's
    ``PENDING``."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, for_update=True
    )
    submission = await team_skills.submit(
        db,
        member,
        body.skill_id,
        source_version=body.source_version,
        replace_version=body.replace_version,
    )
    await db.commit()
    await db.refresh(submission)
    return TeamSkillSubmissionResponse.of(
        submission, team_name=team.name, submitter_name=current_user.name, user_id=current_user.id
    )


@router.get("/teams/{team_id}/skill-submissions")
async def list_team_skill_submissions(
    team_id: uuid.UUID,
    status: TeamSkillSubmissionStatus | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamSkillSubmissionResponse]:
    """The team's submissions, newest first — for its admins. A member
    reads their own through ``GET /me/skill-submissions``."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.ADMIN
    )
    return await team_skills.list_of_team(db, team, current_user.id, status)


@router.get("/me/skill-submissions")
async def list_my_skill_submissions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamSkillSubmissionResponse]:
    """The caller's pending and recent submissions to their active teams, newest first."""
    return await team_skills.list_of_user(db, current_user)


@router.get("/teams/{team_id}/skill-submissions/{submission_id}/download-url")
async def get_team_skill_submission_download_url(
    team_id: uuid.UUID,
    submission_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> DownloadUrlResponse:
    """A presigned GET for the submitted bundle, for its reviewers to read
    before deciding, and its author."""
    _, member = await team_access.require_team(db, user_id=current_user.id, team_id=team_id)
    submission = await team_skills.get_submission(db, member, submission_id)
    return skill_download_url(submission.name, submission.bundle_key)


@router.post("/teams/{team_id}/skill-submissions/{submission_id}/approve")
@limiter.limit("30/minute")
async def approve_team_skill_submission(
    request: Request,
    team_id: uuid.UUID,
    submission_id: int,
    body: TeamSkillApproval | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamSkillSubmissionResponse:
    """Put the submission up as the team's skill of its name. 409
    ``team_skill_submission_settled`` once it was reviewed."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.ADMIN, for_update=True
    )
    submission = await team_skills.get_submission(db, member, submission_id)
    await team_skills.approve(
        db, member, submission, replace_version=body.replace_version if body else None
    )
    return await _reviewed(db, team.name, submission, current_user.id)


@router.post("/teams/{team_id}/skill-submissions/{submission_id}/reject")
@limiter.limit("30/minute")
async def reject_team_skill_submission(
    request: Request,
    team_id: uuid.UUID,
    submission_id: int,
    body: TeamSkillReject,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamSkillSubmissionResponse:
    """Turn the submission down with a note for its author. 409
    ``team_skill_submission_settled`` once it was reviewed."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.ADMIN, for_update=True
    )
    submission = await team_skills.get_submission(db, member, submission_id)
    team_skills.reject(member, submission, body.note)
    return await _reviewed(db, team.name, submission, current_user.id)


@router.delete(
    "/teams/{team_id}/skill-submissions/{submission_id}", status_code=status.HTTP_204_NO_CONTENT
)
@limiter.limit("30/minute")
async def withdraw_team_skill_submission(
    request: Request,
    team_id: uuid.UUID,
    submission_id: int,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Withdraw one of the caller's own waiting submissions; its copy is
    deleted once that has committed."""
    _, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, for_update=True
    )
    submission = await team_skills.get_submission(db, member, submission_id)
    bundle_key = await team_skills.withdraw(db, member, submission)
    await db.commit()
    background.add_task(team_skills.discard_bundle, bundle_key)


@router.delete("/teams/{team_id}/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def retire_team_skill(
    request: Request,
    team_id: uuid.UUID,
    skill_id: int,
    version: str = Query(min_length=64, max_length=64),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Take a team skill down — admins only. Approving its name again puts
    it back up, members' switches as they were."""
    await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.ADMIN, for_update=True
    )
    await team_skills.retire(db, team_id, skill_id, version)
    await db.commit()


async def _reviewed(
    db: AsyncSession, team_name: str, submission: TeamSkillSubmission, user_id: int
) -> TeamSkillSubmissionResponse:
    """Commit a review and answer with the submission as it now stands."""
    await db.commit()
    await db.refresh(submission)
    submitter = await db.scalar(select(User.name).where(User.id == submission.submitted_by))
    return TeamSkillSubmissionResponse.of(
        submission, team_name=team_name, submitter_name=submitter or "", user_id=user_id
    )
