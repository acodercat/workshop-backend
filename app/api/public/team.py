"""Teams and their members.

A team is a group of people sharing a library and skills
(``app/models/team.py``). Only accounts an operator lets in may start one
(``user.can_create_teams``); others are added to it by email or join by an
invitation link. Who may do what is the caller's role
(``app/models/team_member.py``), checked by
:func:`app.services.team.access.require_team`. The rules for who is in a
team live in :mod:`app.services.team.members`.

Every change to who is in a team locks the team row first, so a transfer
and another membership change cannot pass each other, and the team cannot
be left without its one owner.
"""

import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.common.email import NormalizedEmail
from app.errors import TeamCreationNotAllowedError, TeamLimitError, TeamTransferLimitError
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.team import (
    TeamCandidate,
    TeamCreate,
    TeamInvitationAccepted,
    TeamInvitationCreate,
    TeamInvitationCreated,
    TeamInvitationPreview,
    TeamInvitationResponse,
    TeamInvitationToken,
    TeamListItem,
    TeamMemberAdd,
    TeamMemberResponse,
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


def _seen_by(member: TeamMemberResponse, caller: TeamMember) -> TeamMemberResponse:
    """A member as ``caller`` may see them: addresses are for the owners,
    who manage the members, and for each member their own."""
    if caller.role is TeamRole.OWNER or member.user_id == caller.user_id:
        return member
    return member.model_copy(update={"email": None})


def _response(team: Team, role: TeamRole, member_count: int) -> TeamResponse:
    return TeamResponse(
        id=team.id,
        name=team.name,
        role=role,
        member_count=member_count,
        created_at=team.created_at,
    )


async def _owned_team_count(db: AsyncSession, user_id: int) -> int:
    """Live teams ``user_id`` owns. Unserialized against concurrent creates
    or transfers, like the project cap: putting a user one over a soft
    limit is not worth a user-row lock."""
    return (
        await db.scalar(
            select(func.count(Team.id))
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(
                TeamMember.user_id == user_id,
                TeamMember.role == TeamRole.OWNER,
                Team.deleted_at.is_(None),
            )
        )
        or 0
    )


@router.get("/teams")
async def list_teams(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamListItem]:
    """The teams the caller is in, oldest first, each with their role."""
    counted = aliased(TeamMember)
    member_count = select(func.count()).where(counted.team_id == Team.id).scalar_subquery()
    # The creator may no longer be the owner.
    owner = aliased(TeamMember)
    owner_name = (
        select(User.name)
        .join(owner, owner.user_id == User.id)
        .where(owner.team_id == Team.id, owner.role == TeamRole.OWNER)
        .limit(1)
        .scalar_subquery()
    )
    rows = await db.execute(
        select(
            Team.id,
            Team.name,
            Team.created_at,
            TeamMember.role,
            member_count.label("member_count"),
            owner_name.label("owner_name"),
        )
        .join(TeamMember, TeamMember.team_id == Team.id)
        .where(TeamMember.user_id == current_user.id, Team.deleted_at.is_(None))
        .order_by(Team.created_at, Team.id)
    )
    return [TeamListItem.model_validate(row) for row in rows.mappings()]


@router.post("/teams", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_team(
    request: Request,
    body: TeamCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamResponse:
    """Start a team, with the caller its only member and owner; members
    are added afterwards. 403 ``team_creation_not_allowed`` without the
    operator's switch, 403 ``team_limit`` at the per-account cap."""
    if not current_user.can_create_teams:
        raise TeamCreationNotAllowedError("This account may not create teams.")
    if await _owned_team_count(db, current_user.id) >= _MAX_TEAMS_PER_USER:
        raise TeamLimitError(_MAX_TEAMS_PER_USER)
    team = Team(name=body.name, created_by=current_user.id)
    db.add(team)
    await db.flush()
    db.add(TeamMember(team_id=team.id, user_id=current_user.id, role=TeamRole.OWNER))
    await db.commit()
    await db.refresh(team)
    return _response(team, TeamRole.OWNER, 1)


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
    return [_seen_by(member, caller) for member in await team_members.list_members(db, team.id)]


@router.get("/teams/{team_id}/candidates")
# Tighter than the rest: every owner of every team may look addresses up,
# so this bounds how many addresses one account can test.
@limiter.limit("10/minute;100/hour")
async def find_team_candidate(
    request: Request,
    team_id: uuid.UUID,
    email: NormalizedEmail = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamCandidate:
    """Whether an account has ``email``, and its role in the team, checked
    before adding it. Owners only, an exact address only; 404
    ``team_account_not_found`` when no account has it."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER
    )
    return await team_members.find_candidate(db, team.id, email)


@router.post("/teams/{team_id}/members", status_code=status.HTTP_201_CREATED)
# As tight as looking an address up, since adding answers the same question.
@limiter.limit("10/minute;100/hour")
async def add_team_member(
    request: Request,
    team_id: uuid.UUID,
    body: TeamMemberAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamMemberResponse:
    """Add the account ``email`` names, with ``role`` (a member unless it
    says admin). Owners only. 404 ``team_account_not_found`` when no
    account has the address, 409 ``team_member_exists`` for someone already
    in, 403 ``team_member_limit`` for a full team."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    added = await team_members.add_by_email(db, team.id, body.email, body.role)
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
    """Give a member another role. Owners only.

    ``OWNER`` transfers the team's one ownership: that member becomes the
    owner and whoever was owner becomes an admin. 409 ``team_last_owner``
    when the owner takes a lesser role. 403 ``team_transfer_limit`` when
    the new owner already owns as many teams as an account may."""
    team, caller = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    member, user = await team_members.require_member(db, team.id, user_id)
    if body.role is TeamRole.OWNER:
        if member.user_id != caller.user_id:
            if await _owned_team_count(db, member.user_id) >= _MAX_TEAMS_PER_USER:
                raise TeamTransferLimitError(_MAX_TEAMS_PER_USER)
            await team_members.transfer_ownership(db, caller, member)
    else:
        team_members.set_role(member, body.role)
    await db.commit()
    return _seen_by(team_members.member_response(member, user), caller)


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
    member leaving (their own ``user_id``). 409 ``team_last_owner`` for
    the owner, who transfers the role instead of leaving."""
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


@router.get("/teams/{team_id}/invitations")
async def list_team_invitations(
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamInvitationResponse]:
    """The team's latest invitations, active ones first. Owners only."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER
    )
    return await team_members.list_invitations(db, team.id)


@router.post("/teams/{team_id}/invitations", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_team_invitation(
    request: Request,
    team_id: uuid.UUID,
    body: TeamInvitationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamInvitationCreated:
    """Mint an invitation link for members or admins, which everyone who
    opens it may use until it expires or is revoked. Owners only; 403
    ``team_invitation_limit`` at the active-link cap. The token is in this
    answer and nowhere else."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    created = await team_members.create_invitation(
        db, team_id=team.id, role=body.role, created_by=current_user.id
    )
    await db.commit()
    return created


@router.delete(
    "/teams/{team_id}/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT
)
@limiter.limit("30/minute")
async def revoke_team_invitation(
    request: Request,
    team_id: uuid.UUID,
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Revoke an invitation, so its link no longer works. Owners only; 404
    ``team_invitation_not_found`` for one the team does not have. Revoking
    one already revoked changes nothing."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER
    )
    await team_members.revoke_invitation(db, team.id, invitation_id)
    await db.commit()


@router.post("/team-invitations/preview")
@limiter.limit("30/minute")
async def preview_team_invitation(
    request: Request,
    body: TeamInvitationToken,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamInvitationPreview:
    """What an invitation link offers — the team, the role, who sent it —
    for the caller to decide before joining. 410 ``team_invitation_invalid``
    for one that cannot be used."""
    return await team_members.preview_invitation(db, token=body.token, user_id=current_user.id)


@router.post("/team-invitations/accept")
@limiter.limit("10/minute")
async def accept_team_invitation(
    request: Request,
    body: TeamInvitationToken,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TeamInvitationAccepted:
    """Join the team an invitation link is for. 410
    ``team_invitation_invalid`` for one that cannot be used, whoever opens
    it; 403 ``team_member_limit`` for a full team. A member already keeps
    their role."""
    accepted = await team_members.accept_invitation(db, token=body.token, user_id=current_user.id)
    await db.commit()
    return accepted
