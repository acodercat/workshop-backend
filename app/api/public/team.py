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

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.errors import (
    TeamCreationConflictError,
    TeamCreationNotAllowedError,
    TeamLimitError,
    TeamMemberLimitError,
    TeamTransferLimitError,
)
from app.models.team import Team
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.team import (
    TeamArchive,
    TeamCandidate,
    TeamCreate,
    TeamCreated,
    TeamInvitationAccepted,
    TeamInvitationCreate,
    TeamInvitationCreated,
    TeamInvitationPreview,
    TeamInvitationResponse,
    TeamInvitationToken,
    TeamListItem,
    TeamMemberCheck,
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
    """Serialize creates, restores and transfers against the same owner's cap.

    Lock any existing team first. Creation and replay only read existing teams.
    """
    await db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))
    return (
        await db.scalar(
            select(func.count(Team.id))
            .join(TeamMember, TeamMember.team_id == Team.id)
            .where(
                TeamMember.user_id == user_id,
                TeamMember.role == TeamRole.OWNER,
                Team.deleted_at.is_(None),
                Team.archived_at.is_(None),
            )
        )
        or 0
    )


@router.get("/teams")
async def list_teams(
    archived: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamListItem]:
    """Active teams, or the archives the caller owns and can restore."""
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
        .where(
            (Team.archived_at.is_not(None) & (TeamMember.role == TeamRole.OWNER))
            if archived
            else Team.archived_at.is_(None)
        )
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
) -> TeamCreated:
    """Create the team and its initial membership in one transaction."""
    if not current_user.can_create_teams:
        raise TeamCreationNotAllowedError("This account may not create teams.")
    owned = await _owned_team_count(db, current_user.id)
    # The owner lock serializes retries. Scope the form's request id to the
    # account so a lost response can be retried without creating another team.
    team_id = (
        uuid.uuid5(uuid.NAMESPACE_URL, f"office/teams/{current_user.id}/{body.request_id}")
        if body.request_id
        else uuid.uuid4()
    )
    existing = await db.get(Team, team_id) if body.request_id else None
    if existing is None and owned >= _MAX_TEAMS_PER_USER:
        raise TeamLimitError(_MAX_TEAMS_PER_USER)
    matches = await team_members.accounts_by_email(db, body.emails)
    members = {users[0].id for users in matches.values() if len(users) == 1}
    members.add(current_user.id)
    if existing is not None:
        team, _ = await team_access.require_team(
            db,
            team_id=team_id,
            user_id=current_user.id,
            role=TeamRole.OWNER,
            include_archived=True,
        )
        joined = set(
            await db.scalars(select(TeamMember.user_id).where(TeamMember.team_id == team_id))
        )
        if team.name != body.name or joined != members:
            raise TeamCreationConflictError("The team was already created with different details.")
    else:
        if len(members) > team_members.MAX_MEMBERS_PER_TEAM:
            raise TeamMemberLimitError(team_members.MAX_MEMBERS_PER_TEAM)
        team = Team(id=team_id, name=body.name, created_by=current_user.id)
        db.add(team)
        await db.flush()
        db.add_all(
            TeamMember(
                team_id=team_id,
                user_id=uid,
                role=TeamRole.OWNER if uid == current_user.id else TeamRole.MEMBER,
            )
            for uid in members
        )
        await db.commit()
        await db.refresh(team)
    return TeamCreated(
        **_response(team, TeamRole.OWNER, len(members)).model_dump(),
        archived=team.archived_at is not None,
        unmatched_emails=[address for address, users in matches.items() if not users],
        ambiguous_emails=[address for address, users in matches.items() if len(users) > 1],
    )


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
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    team.name = body.name
    await db.commit()
    await db.refresh(team)
    return _response(team, member.role, await team_members.count(db, team.id))


@router.put("/teams/{team_id}/archive", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def set_team_archive(
    request: Request,
    team_id: uuid.UUID,
    body: TeamArchive,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Only the owner can freeze or reopen a team. Resource state is untouched."""
    team, _ = await team_access.require_team(
        db,
        user_id=current_user.id,
        team_id=team_id,
        role=TeamRole.OWNER,
        for_update=True,
        include_archived=True,
    )
    if (team.archived_at is not None) == body.archived:
        return
    if body.archived:
        team.archived_at = func.now()
    else:
        if await _owned_team_count(db, current_user.id) >= _MAX_TEAMS_PER_USER:
            raise TeamLimitError(_MAX_TEAMS_PER_USER)
        team.archived_at = None
    await db.commit()


@router.delete("/teams/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_team(
    request: Request,
    team_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Delete the team, and the files in its library: it is gone for every
    member at once. Owners only.

    An archived team is deleted as it is. Restoring it first would need a
    free place among the owner's active teams, which they may not have.
    """
    team, _ = await team_access.require_team(
        db,
        user_id=current_user.id,
        team_id=team_id,
        role=TeamRole.OWNER,
        for_update=True,
        include_archived=True,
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


@router.post("/teams/{team_id}/member-checks")
# Every owner of every team may check addresses, so this bounds how many one
# account can test: up to ``MAX_EMAILS_PER_REQUEST`` a request, a thousand an
# hour — enough to fill a team twice over.
@limiter.limit("5/minute;20/hour")
async def check_team_members(
    request: Request,
    team_id: uuid.UUID,
    body: TeamMemberCheck,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamCandidate]:
    """Which of ``emails`` an account has, and their roles in the team,
    checked before adding them. Owners only, exact addresses only."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER
    )
    return await team_members.check_emails(db, team.id, body.emails)


@router.post("/teams/{team_id}/members", status_code=status.HTTP_201_CREATED)
# As tight as checking, since adding answers the same question.
@limiter.limit("5/minute;20/hour")
async def add_team_members(
    request: Request,
    team_id: uuid.UUID,
    body: TeamMembersAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[TeamMemberResponse]:
    """Add the accounts ``emails`` name, all with ``role`` (members unless
    it says admin), and return the ones added. Owners only. An address with
    no account, or whose account is already in, is skipped; 403
    ``team_member_limit``, adding nobody, when they would not all fit."""
    team, _ = await team_access.require_team(
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
    )
    added = await team_members.add_by_emails(db, team.id, body.emails, body.role)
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
    """Mint a member invitation link, which everyone who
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
        db, user_id=current_user.id, team_id=team_id, role=TeamRole.OWNER, for_update=True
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
