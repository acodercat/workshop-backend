"""Teams and their members.

A team is a group of people sharing a library and skills
(``app/models/team.py``). Only an account an operator has let create teams
may start one (403 ``team_creation_not_allowed``); anyone may be added to
one. Who may do what is the caller's role (``app/models/team_member.py``),
checked by :func:`app.services.team.access.require_team`. The rules for who
is in a team live in :mod:`app.services.team.members`.

Every change to who is in a team locks the team row first, so two owners
demoting each other at once cannot leave it with none.
"""

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.errors import TeamCreationNotAllowedError, TeamLimitError
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.team import (
    MembersAdded,
    TeamCreate,
    TeamCreated,
    TeamMemberResponse,
    TeamMembersAdd,
    TeamMemberUpdate,
    TeamResponse,
    TeamUpdate,
)
from app.services.library import files as library_files
from app.services.team import access as team_access, members as team_members

router = APIRouter(tags=["teams"])

# Per-account cap on the live teams a user owns. Bounds rows, and the
# client's one-request read of the whole list.
_MAX_TEAMS_PER_USER = 20


def _response(team: Team, role: TeamRole, member_count: int) -> TeamResponse:
    return TeamResponse(
        id=team.id,
        name=team.name,
        role=role,
        member_count=member_count,
        created_at=team.created_at,
    )


async def _assert_headroom(db: AsyncSession, user_id: int) -> None:
    """Refuse a team the caller has no room for. Race-acceptable, like the
    project cap: two concurrent creates could each pass and put the user one
    over, which is not worth a lock for a soft limit."""
    owned = await db.scalar(
        select(func.count(Team.id))
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(
            TeamMember.user_id == user_id,
            TeamMember.role == TeamRole.OWNER,
            Team.deleted_at.is_(None),
        )
    )
    if owned is not None and owned >= _MAX_TEAMS_PER_USER:
        raise TeamLimitError(_MAX_TEAMS_PER_USER)


@router.get("/teams")
async def list_teams(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamResponse]:
    """The teams the caller is in, oldest first, each with their role."""
    counted = aliased(TeamMember)
    member_count = select(func.count()).where(counted.team_id == Team.id).scalar_subquery()
    rows = await db.execute(
        select(Team, TeamMember.role, member_count)
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(TeamMember.user_id == current_user.id, Team.deleted_at.is_(None))
        .order_by(Team.created_at, Team.id)
    )
    return [_response(team, role, count) for team, role, count in rows.tuples()]


@router.post("/teams", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_team(
    request: Request,
    body: TeamCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamCreated:
    """Start a team, with the caller its owner, and add the accounts
    ``member_emails`` name as members. 403 ``team_creation_not_allowed``
    for an account not let create teams; 403 ``team_limit`` at the
    per-account cap."""
    if not current_user.can_create_teams:
        raise TeamCreationNotAllowedError("This account may not create teams.")
    await _assert_headroom(db, current_user.id)
    team = Team(name=body.name, created_by=current_user.id)
    db.add(team)
    await db.flush()
    db.add(team_members.owner_of(team.id, current_user.id))
    await db.flush()
    added = await team_members.add_by_email(db, team.id, body.member_emails)
    await db.commit()
    await db.refresh(team)
    return TeamCreated(team=_response(team, TeamRole.OWNER, 1 + len(added.added)), members=added)


@router.get("/teams/{team_id}")
async def get_team(
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamResponse:
    team, member = await team_access.require_team(db, user_id=current_user.id, team_id=team_id)
    return _response(team, member.role, await team_members.count(db, team.id))


@router.patch("/teams/{team_id}")
@limiter.limit("30/minute")
async def update_team(
    request: Request,
    team_id: uuid.UUID,
    body: TeamUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamResponse:
    """Rename the team. Owners only."""
    team, member = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER
    )
    team.name = body.name
    await db.commit()
    await db.refresh(team)
    return _response(team, member.role, await team_members.count(db, team.id))


@router.delete("/teams/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_team(
    request: Request,
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Delete the team, and the files in its library: it is gone for every
    member at once. Owners only."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    team.deleted_at = func.now()
    await library_files.remove_of_team(db, team.id)
    await db.commit()


@router.get("/teams/{team_id}/members")
async def list_team_members(
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamMemberResponse]:
    """The team's members: owners, then admins, then members, each in the
    order they joined. Email addresses are for the owners, who manage the
    members; anyone else sees only their own."""
    team, caller = await team_access.require_team(db, user_id=current_user.id, team_id=team_id)
    members = await team_members.list_members(db, team.id)
    if caller.role is TeamRole.OWNER:
        return members
    return [
        member if member.user_id == current_user.id else member.model_copy(update={"email": None})
        for member in members
    ]


@router.post("/teams/{team_id}/members")
@limiter.limit("30/minute")
async def add_team_members(
    request: Request,
    team_id: uuid.UUID,
    body: TeamMembersAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> MembersAdded:
    """Add the accounts ``emails`` name as members. Owners only. An address
    that matches no account is returned in ``not_found`` rather than
    refused, so the rest are still added; 403 ``team_member_limit`` if the
    team would grow past its cap, and then nobody is."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    added = await team_members.add_by_email(db, team.id, body.emails)
    await db.commit()
    return added


@router.patch("/teams/{team_id}/members/{user_id}")
@limiter.limit("30/minute")
async def update_team_member(
    request: Request,
    team_id: uuid.UUID,
    user_id: int,
    body: TeamMemberUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamMemberResponse:
    """Give a member another role. Owners only; 409 ``team_last_owner`` for
    the last owner stepping down."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    member, user = await team_members.require_member(db, team.id, user_id)
    await team_members.set_role(db, member, body.role)
    await db.commit()
    return team_members.member_response(member, user)


@router.delete("/teams/{team_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def remove_team_member(
    request: Request,
    team_id: uuid.UUID,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Take a member out of the team — an owner removing someone, or a
    member leaving (their own ``user_id``). 409 ``team_last_owner`` for the
    last owner."""
    leaving = user_id == current_user.id
    team, _ = await team_access.require_team(
        db,
        user_id=current_user.id,
        team_id=team_id,
        role=TeamRole.MEMBER if leaving else TeamRole.OWNER,
        for_update=True,
    )
    member, _ = await team_members.require_member(db, team.id, user_id)
    await team_members.remove(db, member)
    await db.commit()
