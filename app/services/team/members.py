"""Who is in a team: checking addresses and adding members by email,
invitation links, their roles, removing them.

Who may do what is :mod:`app.services.team.access`. Every change here runs
on a locked team row — the endpoint locks it ``FOR UPDATE``, and accepting
an invitation locks it here — so a transfer and a removal cannot pass each
other, and two additions at once cannot both pass the size cap. Nothing
here commits; the caller owns the transaction.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    TeamInvitationInvalidError,
    TeamInvitationLimitError,
    TeamInvitationNotFoundError,
    TeamLastOwnerError,
    TeamMemberLimitError,
    TeamMemberNotFoundError,
)
from app.models.team import Team
from app.models.team_invitation import INVITATION_LIFETIME, TeamInvitation
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User, UserStatus
from app.schemas.team import (
    JoiningRole,
    TeamCandidate,
    TeamInvitationAccepted,
    TeamInvitationCreated,
    TeamInvitationPreview,
    TeamInvitationResponse,
    TeamInvitationStatus,
    TeamMemberResponse,
)

# How many people one team may hold. Bounds the member list, which is read
# whole.
MAX_MEMBERS_PER_TEAM = 500

# How many invitation links may be live at once. Each is a bearer
# credential anyone it is forwarded to can use.
MAX_ACTIVE_INVITATIONS_PER_TEAM = 10

# What the invitation history shows. Older ones are spent or expired, and
# nothing can be done with them.
_INVITATIONS_SHOWN = 50

_ROLE_ORDER = case({TeamRole.OWNER: 0, TeamRole.ADMIN: 1}, value=TeamMember.role, else_=2)


async def list_members(db: AsyncSession, team_id: uuid.UUID) -> list[TeamMemberResponse]:
    """The team's members, owners first, then admins, each in the order
    they joined."""
    rows = await db.execute(
        select(TeamMember, User)
        .join(User, User.id == TeamMember.user_id)
        .where(TeamMember.team_id == team_id)
        .order_by(_ROLE_ORDER, TeamMember.created_at, TeamMember.user_id)
    )
    return [member_response(member, user) for member, user in rows.tuples()]


def member_response(member: TeamMember, user: User) -> TeamMemberResponse:
    return TeamMemberResponse(
        user_id=user.id,
        name=user.name,
        email=user.email,
        avatar_revision=user.avatar_revision,
        role=member.role,
        joined_at=member.created_at,
    )


async def count(db: AsyncSession, team_id: uuid.UUID) -> int:
    return (
        await db.scalar(
            select(func.count()).select_from(TeamMember).where(TeamMember.team_id == team_id)
        )
        or 0
    )


async def require_member(
    db: AsyncSession, team_id: uuid.UUID, user_id: int
) -> tuple[TeamMember, User]:
    """A member of the team, with their account. Raises
    :class:`~app.errors.TeamMemberNotFoundError` for anyone not in it."""
    row = (
        await db.execute(
            select(TeamMember, User)
            .join(User, User.id == TeamMember.user_id)
            .where(TeamMember.team_id == team_id, TeamMember.user_id == user_id)
        )
    ).one_or_none()
    if row is None:
        raise TeamMemberNotFoundError("Member not found.")
    member, user = row
    return member, user


async def _accounts_by_email(db: AsyncSession, emails: list[str]) -> dict[str, User]:
    """The active account each address (normalized: lower case) names,
    matched ignoring case; an address no account has is left out. Where
    more than one account has an address — a row from before sign-in was
    federated, say — the one signed in most recently is meant."""
    address = func.lower(User.email)
    rows = await db.execute(
        select(address, User)
        .where(address.in_(emails), User.status == UserStatus.ACTIVE)
        .order_by(User.last_login_at.desc().nulls_last(), User.id.desc())
    )
    accounts: dict[str, User] = {}
    for email, user in rows.tuples():
        accounts.setdefault(email, user)
    return accounts


async def _role_of(db: AsyncSession, team_id: uuid.UUID, user_id: int) -> TeamRole | None:
    return await db.scalar(
        select(TeamMember.role).where(TeamMember.team_id == team_id, TeamMember.user_id == user_id)
    )


async def _roles_in(
    db: AsyncSession, team_id: uuid.UUID, user_ids: list[int]
) -> dict[int, TeamRole]:
    rows = await db.execute(
        select(TeamMember.user_id, TeamMember.role).where(
            TeamMember.team_id == team_id, TeamMember.user_id.in_(user_ids)
        )
    )
    return dict(rows.tuples().all())


async def check_emails(
    db: AsyncSession, team_id: uuid.UUID, emails: list[str]
) -> list[TeamCandidate]:
    """Each address (normalized), in order: whether an account has it and
    its role in the team. Only exact addresses match, so this cannot list
    accounts."""
    accounts = await _accounts_by_email(db, emails)
    roles = await _roles_in(db, team_id, [user.id for user in accounts.values()])
    candidates = []
    for email in emails:
        user = accounts.get(email)
        role = roles.get(user.id) if user else None
        candidates.append(TeamCandidate(email=email, has_account=user is not None, role=role))
    return candidates


async def _join(db: AsyncSession, team_id: uuid.UUID, user_id: int, role: TeamRole) -> TeamMember:
    """Make someone not yet in the team a member. Raises
    :class:`~app.errors.TeamMemberLimitError` for a full team."""
    if await count(db, team_id) >= MAX_MEMBERS_PER_TEAM:
        raise TeamMemberLimitError(MAX_MEMBERS_PER_TEAM)
    member = TeamMember(team_id=team_id, user_id=user_id, role=role)
    db.add(member)
    await db.flush()
    await db.refresh(member)
    return member


async def add_by_emails(
    db: AsyncSession, team_id: uuid.UUID, emails: list[str], role: TeamRole
) -> list[TeamMemberResponse]:
    """Add the accounts these addresses (normalized) name, with ``role``,
    and return them in the addresses' order.

    An address no account has, or whose account is already in (keeping its
    role), is skipped: the owner checked the list just before, and anything
    that changed since is shown by what comes back. Raises
    :class:`~app.errors.TeamMemberLimitError`, adding nobody, when they
    would not all fit.
    """
    accounts = await _accounts_by_email(db, emails)
    roles = await _roles_in(db, team_id, [user.id for user in accounts.values()])
    joining = [user for email in emails if (user := accounts.get(email)) and user.id not in roles]
    if await count(db, team_id) + len(joining) > MAX_MEMBERS_PER_TEAM:
        raise TeamMemberLimitError(MAX_MEMBERS_PER_TEAM)
    members = [TeamMember(team_id=team_id, user_id=user.id, role=role) for user in joining]
    db.add_all(members)
    await db.flush()
    return [member_response(member, user) for member, user in zip(members, joining, strict=True)]


def set_role(member: TeamMember, role: JoiningRole) -> None:
    """Give a non-owner another role (``MEMBER`` or ``ADMIN``). Raises
    :class:`~app.errors.TeamLastOwnerError` for the owner: a team has one,
    so ownership is transferred, not stepped down from."""
    if member.role is TeamRole.OWNER:
        raise TeamLastOwnerError("A team has one owner; transfer it instead of stepping down.")
    member.role = role


async def transfer_ownership(
    db: AsyncSession, current_owner: TeamMember, new_owner: TeamMember
) -> None:
    """Hand the team's one ownership from ``current_owner`` to
    ``new_owner``. The previous owner becomes an admin and loses the links
    they made. Flushed before promoting so the one-owner index never sees
    two owners."""
    if current_owner.user_id == new_owner.user_id:
        return
    current_owner.role = TeamRole.ADMIN
    await _revoke_invitations_by(db, current_owner)
    await db.flush()
    new_owner.role = TeamRole.OWNER


async def remove(db: AsyncSession, member: TeamMember) -> None:
    """Take a member out of the team — removed by the owner, or leaving.
    Raises :class:`~app.errors.TeamLastOwnerError` for the owner, who
    transfers the role instead of leaving.
    """
    if member.role is TeamRole.OWNER:
        raise TeamLastOwnerError("A team has one owner; transfer it instead of leaving.")
    await db.delete(member)


# ── Invitations ──────────────────────────────────────────────────────────


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _invitation_status(invitation: TeamInvitation, now: datetime) -> TeamInvitationStatus:
    if invitation.revoked_at is not None:
        return TeamInvitationStatus.REVOKED
    if invitation.expires_at <= now:
        return TeamInvitationStatus.EXPIRED
    return TeamInvitationStatus.ACTIVE


def _invitation_response(invitation: TeamInvitation, now: datetime) -> TeamInvitationResponse:
    return TeamInvitationResponse(
        id=invitation.id,
        role=invitation.role,
        status=_invitation_status(invitation, now),
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        use_count=invitation.use_count,
    )


async def create_invitation(
    db: AsyncSession, *, team_id: uuid.UUID, role: TeamRole, created_by: int
) -> TeamInvitationCreated:
    """A new invitation, and its token — the only time the token exists
    outside the link. Raises :class:`~app.errors.TeamInvitationLimitError`
    when the team already holds the most active links it may."""
    now = datetime.now(UTC)
    active = await db.scalar(
        select(func.count())
        .select_from(TeamInvitation)
        .where(
            TeamInvitation.team_id == team_id,
            TeamInvitation.revoked_at.is_(None),
            TeamInvitation.expires_at > now,
        )
    )
    if (active or 0) >= MAX_ACTIVE_INVITATIONS_PER_TEAM:
        raise TeamInvitationLimitError(MAX_ACTIVE_INVITATIONS_PER_TEAM)
    token = secrets.token_urlsafe(32)
    invitation = TeamInvitation(
        team_id=team_id,
        token_hash=_token_hash(token),
        role=role,
        created_by=created_by,
        expires_at=now + INVITATION_LIFETIME,
    )
    db.add(invitation)
    await db.flush()
    await db.refresh(invitation)
    return TeamInvitationCreated(invitation=_invitation_response(invitation, now), token=token)


async def list_invitations(db: AsyncSession, team_id: uuid.UUID) -> list[TeamInvitationResponse]:
    """The team's latest invitations, active ones first, then newest first."""
    now = datetime.now(UTC)
    is_active = TeamInvitation.revoked_at.is_(None) & (TeamInvitation.expires_at > now)
    invitations = await db.scalars(
        select(TeamInvitation)
        .where(TeamInvitation.team_id == team_id)
        .order_by(is_active.desc(), TeamInvitation.created_at.desc())
        .limit(_INVITATIONS_SHOWN)
    )
    return [_invitation_response(invitation, now) for invitation in invitations]


async def revoke_invitation(db: AsyncSession, team_id: uuid.UUID, invitation_id: uuid.UUID) -> None:
    """Revoke an invitation, so its link no longer works. Raises
    :class:`~app.errors.TeamInvitationNotFoundError` for one the team does
    not have; one already revoked is left as it is."""
    invitation = await db.scalar(
        select(TeamInvitation).where(
            TeamInvitation.id == invitation_id, TeamInvitation.team_id == team_id
        )
    )
    if invitation is None:
        raise TeamInvitationNotFoundError("Invitation not found.")
    if invitation.revoked_at is None:
        invitation.revoked_at = func.now()


async def _usable_invitation(
    db: AsyncSession, token: str, *, for_update: bool = False
) -> tuple[TeamInvitation, Team]:
    """The invitation ``token`` is for, with its team. Raises
    :class:`~app.errors.TeamInvitationInvalidError` for a token that is
    unknown, revoked or expired, or for a deleted team — whoever opens it.
    ``for_update`` takes the team's lock, and the invitation's: a locked row
    is read again once the lock is had, so a join counts on the latest count
    and sees a revoke made while it waited."""
    query = (
        select(TeamInvitation, Team)
        .join(Team, Team.id == TeamInvitation.team_id)
        .where(TeamInvitation.token_hash == _token_hash(token), Team.deleted_at.is_(None))
    )
    if for_update:
        query = query.with_for_update(of=(Team, TeamInvitation))
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise TeamInvitationInvalidError("The invitation cannot be used.")
    invitation, team = row
    if _invitation_status(invitation, datetime.now(UTC)) is not TeamInvitationStatus.ACTIVE:
        raise TeamInvitationInvalidError("The invitation cannot be used.")
    return invitation, team


async def preview_invitation(
    db: AsyncSession, *, token: str, user_id: int
) -> TeamInvitationPreview:
    """What the invitation offers ``user_id``, for them to decide on before
    joining. Raises as :func:`_usable_invitation` does."""
    invitation, team = await _usable_invitation(db, token)
    inviter = (
        await db.get(User, invitation.created_by) if invitation.created_by is not None else None
    )
    return TeamInvitationPreview(
        team_id=team.id,
        team_name=team.name,
        role=invitation.role,
        inviter_name=inviter.name if inviter else None,
        member=await _role_of(db, team.id, user_id) is not None,
    )


async def accept_invitation(
    db: AsyncSession, *, token: str, user_id: int
) -> TeamInvitationAccepted:
    """Join the team an invitation is for.

    Raises :class:`~app.errors.TeamInvitationInvalidError` for a link that
    cannot be used (see :func:`_usable_invitation`);
    :class:`~app.errors.TeamMemberLimitError` for a full team. Someone
    already a member keeps their role (a link is not a way to lower anyone)
    and is not counted as joining.

    Locks the team row, as every change to who is in a team does, so many
    people opening one link at once cannot pass the size cap together.
    """
    invitation, _ = await _usable_invitation(db, token, for_update=True)
    current = await _role_of(db, invitation.team_id, user_id)
    if current is not None:
        return TeamInvitationAccepted(team_id=invitation.team_id, role=current, joined=False)
    await _join(db, invitation.team_id, user_id, invitation.role)
    invitation.use_count += 1
    await db.flush()
    return TeamInvitationAccepted(team_id=invitation.team_id, role=invitation.role, joined=True)


async def _revoke_invitations_by(db: AsyncSession, member: TeamMember) -> None:
    """Revoke the invitations ``member`` created: a link is the owner
    vouching for whoever holds it, and a transfer means they no longer
    are."""
    await db.execute(
        update(TeamInvitation)
        .where(
            TeamInvitation.team_id == member.team_id,
            TeamInvitation.created_by == member.user_id,
            TeamInvitation.revoked_at.is_(None),
        )
        .values(revoked_at=func.now())
    )
