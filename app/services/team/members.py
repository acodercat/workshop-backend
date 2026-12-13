"""Who is in a team: adding members by email, their roles, removing them.

Who may do what is :mod:`app.services.team.access`. Every change here runs
on a team row the endpoint has locked ``FOR UPDATE``, so two owners
demoting each other at once cannot both pass the last-owner check, and two
additions at once cannot both pass the size cap. Nothing here commits; the
caller owns the transaction.
"""

import uuid

from sqlalchemy import case, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import TeamLastOwnerError, TeamMemberLimitError, TeamMemberNotFoundError
from app.models.team_member import TeamMember, TeamRole
from app.models.user import User, UserStatus
from app.schemas.team import MembersAdded, TeamMemberResponse

# How many people one team may hold. Bounds the member list, which is read
# whole.
MAX_MEMBERS_PER_TEAM = 500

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


def owner_of(team_id: uuid.UUID, user_id: int) -> TeamMember:
    """The membership that makes a team's creator its first owner."""
    return TeamMember(team_id=team_id, user_id=user_id, role=TeamRole.OWNER)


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
    return row[0], row[1]


async def add_by_email(db: AsyncSession, team_id: uuid.UUID, emails: list[str]) -> MembersAdded:
    """Add the accounts ``emails`` name to the team, as members.

    ``emails`` are normalized (lower case) and distinct. Each one is
    matched against the active accounts' addresses, ignoring case; where
    more than one account has the same address — a row from before sign-in
    was federated, say — the one signed in most recently is meant. An
    address that is already a member's keeps that member's role.

    Raises :class:`~app.errors.TeamMemberLimitError` if the new members
    would take the team past :data:`MAX_MEMBERS_PER_TEAM`; then nobody is
    added.
    """
    if not emails:
        return MembersAdded(added=[], already_members=[], not_found=[])
    address = func.lower(User.email)
    accounts = (
        await db.execute(
            select(address, User)
            .where(address.in_(emails), User.status == UserStatus.ACTIVE)
            .distinct(address)
            .order_by(address, User.last_login_at.desc().nulls_last(), User.id.desc())
        )
    ).tuples()
    user_by_email = dict(accounts.all())
    current = set(
        await db.scalars(
            select(TeamMember.user_id).where(
                TeamMember.team_id == team_id,
                TeamMember.user_id.in_([user.id for user in user_by_email.values()]),
            )
        )
    )
    joining = [
        user_by_email[email]
        for email in emails
        if email in user_by_email and user_by_email[email].id not in current
    ]
    added: list[TeamMemberResponse] = []
    if joining:
        if await count(db, team_id) + len(joining) > MAX_MEMBERS_PER_TEAM:
            raise TeamMemberLimitError(MAX_MEMBERS_PER_TEAM)
        rows = await db.execute(
            insert(TeamMember)
            .values(
                [
                    {"team_id": team_id, "user_id": user.id, "role": TeamRole.MEMBER}
                    for user in joining
                ]
            )
            .returning(TeamMember)
        )
        members = {member.user_id: member for member in rows.scalars()}
        added = [member_response(members[user.id], user) for user in joining]
    return MembersAdded(
        added=added,
        already_members=[
            email
            for email in emails
            if email in user_by_email and user_by_email[email].id in current
        ],
        not_found=[email for email in emails if email not in user_by_email],
    )


async def set_role(db: AsyncSession, member: TeamMember, role: TeamRole) -> None:
    """Give a member another role. Raises
    :class:`~app.errors.TeamLastOwnerError` for the last owner stepping
    down."""
    if member.role is TeamRole.OWNER and role is not TeamRole.OWNER:
        await _assert_another_owner(db, member.team_id)
    member.role = role


async def remove(db: AsyncSession, member: TeamMember) -> None:
    """Take a member out of the team — removed by an owner, or leaving.
    Raises
    :class:`~app.errors.TeamLastOwnerError` for the last owner.
    """
    if member.role is TeamRole.OWNER:
        await _assert_another_owner(db, member.team_id)
    await db.delete(member)


async def _assert_another_owner(db: AsyncSession, team_id: uuid.UUID) -> None:
    owners = await db.scalar(
        select(func.count())
        .select_from(TeamMember)
        .where(TeamMember.team_id == team_id, TeamMember.role == TeamRole.OWNER)
    )
    if (owners or 0) <= 1:
        raise TeamLastOwnerError("A team needs at least one owner.")
