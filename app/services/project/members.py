"""A project's members, and the invitations that add them.

Who may do what is :mod:`app.services.project.access`; this module changes
who is in the project. Every such change runs on a project row locked
``FOR UPDATE`` — by the endpoint for an owner's changes, by :func:`accept`
for a join — so two owners demoting each other at once cannot both pass the
owner check, nor many people opening one link the size cap. Nothing here
commits; the caller owns the transaction.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    ProjectInvitationInvalidError,
    ProjectInvitationLimitError,
    ProjectLastOwnerError,
    ProjectMemberLimitError,
)
from app.models.project import Project
from app.models.project_invitation import INVITATION_LIFETIME, ProjectInvitation
from app.models.project_member import ProjectMember, ProjectRole
from app.models.user import User
from app.schemas.project import (
    InvitationStatus,
    ProjectInvitationPreview,
    ProjectInvitationResponse,
    ProjectMemberResponse,
)

# How many people one project may hold, as a team: a link anyone may use
# needs a bound, and the member list is read whole.
MAX_MEMBERS_PER_PROJECT = 500

# How many invitation links may be live at once. Each is a bearer
# credential anyone it is forwarded to can use.
MAX_ACTIVE_INVITATIONS_PER_PROJECT = 10

# What the invitation history shows. Older ones are revoked or expired, and
# nothing can be done with them.
_INVITATIONS_SHOWN = 50


async def list_members(db: AsyncSession, project_id: uuid.UUID) -> list[ProjectMemberResponse]:
    """The project's members, owners first, then in the order they joined."""
    rows = await db.execute(
        select(ProjectMember, User)
        .join(User, User.id == ProjectMember.user_id)
        .where(ProjectMember.project_id == project_id)
        .order_by(
            (ProjectMember.role == ProjectRole.OWNER).desc(),
            ProjectMember.created_at,
            ProjectMember.user_id,
        )
    )
    return [member_response(member, user) for member, user in rows.tuples()]


def member_response(member: ProjectMember, user: User) -> ProjectMemberResponse:
    return ProjectMemberResponse(
        user_id=user.id,
        name=user.name,
        email=user.email,
        avatar_revision=user.avatar_revision,
        role=member.role,
        joined_at=member.created_at,
    )


async def get_member(
    db: AsyncSession, project_id: uuid.UUID, user_id: int
) -> tuple[ProjectMember, User] | None:
    row = (
        await db.execute(
            select(ProjectMember, User)
            .join(User, User.id == ProjectMember.user_id)
            .where(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id)
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1])


async def set_role(db: AsyncSession, member: ProjectMember, role: ProjectRole) -> None:
    """Give a member another role. Raises
    :class:`~app.errors.ProjectLastOwnerError` for the last owner stepping
    down. An owner stepping down takes back the links they handed out."""
    if member.role == ProjectRole.OWNER and role != ProjectRole.OWNER:
        await _assert_another_owner(db, member.project_id)
        await _revoke_invitations_by(db, member)
    member.role = role


async def remove(db: AsyncSession, member: ProjectMember) -> None:
    """Take a member out of the project — removed by an owner, or leaving.

    Their sessions in the project stay where they are, still theirs: other
    members keep reading what was done in the project. An owner's unused
    invitation links go with them. Raises
    :class:`~app.errors.ProjectLastOwnerError` for the last owner.
    """
    if member.role == ProjectRole.OWNER:
        await _assert_another_owner(db, member.project_id)
        await _revoke_invitations_by(db, member)
    await db.delete(member)


async def _revoke_invitations_by(db: AsyncSession, member: ProjectMember) -> None:
    """Revoke the invitations ``member`` created: a link is an owner
    vouching for whoever holds it, and they no longer can."""
    await db.execute(
        update(ProjectInvitation)
        .where(
            ProjectInvitation.project_id == member.project_id,
            ProjectInvitation.created_by == member.user_id,
            ProjectInvitation.revoked_at.is_(None),
        )
        .values(revoked_at=func.now())
    )


async def _assert_another_owner(db: AsyncSession, project_id: uuid.UUID) -> None:
    owners = await db.scalar(
        select(func.count()).where(
            ProjectMember.project_id == project_id, ProjectMember.role == ProjectRole.OWNER
        )
    )
    if (owners or 0) <= 1:
        raise ProjectLastOwnerError("A project needs at least one owner.")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def invitation_status(invitation: ProjectInvitation, now: datetime) -> InvitationStatus:
    if invitation.revoked_at is not None:
        return InvitationStatus.REVOKED
    if invitation.expires_at <= now:
        return InvitationStatus.EXPIRED
    return InvitationStatus.ACTIVE


def invitation_response(invitation: ProjectInvitation, now: datetime) -> ProjectInvitationResponse:
    return ProjectInvitationResponse(
        id=invitation.id,
        role=invitation.role,
        status=invitation_status(invitation, now),
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        use_count=invitation.use_count,
    )


async def create_invitation(
    db: AsyncSession, *, project_id: uuid.UUID, role: ProjectRole, created_by: int
) -> tuple[ProjectInvitation, str]:
    """A new invitation, and its token — the only time the token exists
    outside the link. Raises
    :class:`~app.errors.ProjectInvitationLimitError` when the project
    already holds the most active links it may."""
    now = datetime.now(UTC)
    active = await db.scalar(
        select(func.count())
        .select_from(ProjectInvitation)
        .where(
            ProjectInvitation.project_id == project_id,
            ProjectInvitation.revoked_at.is_(None),
            ProjectInvitation.expires_at > now,
        )
    )
    if (active or 0) >= MAX_ACTIVE_INVITATIONS_PER_PROJECT:
        raise ProjectInvitationLimitError(MAX_ACTIVE_INVITATIONS_PER_PROJECT)
    token = secrets.token_urlsafe(32)
    invitation = ProjectInvitation(
        project_id=project_id,
        token_hash=_token_hash(token),
        role=role,
        created_by=created_by,
        expires_at=now + INVITATION_LIFETIME,
    )
    db.add(invitation)
    await db.flush()
    await db.refresh(invitation)
    return invitation, token


async def list_invitations(
    db: AsyncSession, project_id: uuid.UUID
) -> list[ProjectInvitationResponse]:
    """The project's latest invitations, active ones first, then newest first."""
    now = datetime.now(UTC)
    is_active = ProjectInvitation.revoked_at.is_(None) & (ProjectInvitation.expires_at > now)
    invitations = await db.scalars(
        select(ProjectInvitation)
        .where(ProjectInvitation.project_id == project_id)
        .order_by(is_active.desc(), ProjectInvitation.created_at.desc())
        .limit(_INVITATIONS_SHOWN)
    )
    return [invitation_response(invitation, now) for invitation in invitations]


async def get_invitation(
    db: AsyncSession, project_id: uuid.UUID, invitation_id: uuid.UUID
) -> ProjectInvitation | None:
    return await db.scalar(
        select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id, ProjectInvitation.project_id == project_id
        )
    )


async def _usable_invitation(
    db: AsyncSession, token: str, *, for_update: bool = False
) -> tuple[ProjectInvitation, Project]:
    """The invitation ``token`` is for, with its project. Raises
    :class:`~app.errors.ProjectInvitationInvalidError` for a token that is
    unknown, revoked or expired, or for a deleted project — whoever opens
    it. ``for_update`` takes the project's lock, and the invitation's: a
    locked row is read again once the lock is had, so a join counts on the
    latest count and sees a revoke made while it waited."""
    query = (
        select(ProjectInvitation, Project)
        .join(Project, Project.id == ProjectInvitation.project_id)
        .where(ProjectInvitation.token_hash == _token_hash(token), Project.deleted_at.is_(None))
    )
    if for_update:
        query = query.with_for_update(of=(Project, ProjectInvitation))
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise ProjectInvitationInvalidError("The invitation cannot be used.")
    invitation, project = row
    if invitation_status(invitation, datetime.now(UTC)) is not InvitationStatus.ACTIVE:
        raise ProjectInvitationInvalidError("The invitation cannot be used.")
    return invitation, project


async def preview_invitation(
    db: AsyncSession, *, token: str, user_id: int
) -> ProjectInvitationPreview:
    """What the invitation offers ``user_id``, for them to decide on before
    joining. Raises as :func:`_usable_invitation` does."""
    invitation, project = await _usable_invitation(db, token)
    inviter = (
        await db.get(User, invitation.created_by) if invitation.created_by is not None else None
    )
    membership = await db.get(ProjectMember, (project.id, user_id))
    return ProjectInvitationPreview(
        project_id=project.id,
        project_name=project.name,
        role=invitation.role,
        inviter_name=inviter.name if inviter else None,
        member=membership is not None,
    )


async def accept(
    db: AsyncSession, *, token: str, user_id: int
) -> tuple[uuid.UUID, ProjectRole, bool]:
    """Join the project an invitation is for: its id, the caller's role in
    it, and whether they joined just now.

    Raises as :func:`_usable_invitation` does, and
    :class:`~app.errors.ProjectMemberLimitError` for a full project. Someone
    already a member keeps their role (a link is not a way to lower anyone)
    and is not counted as joining.
    """
    invitation, project = await _usable_invitation(db, token, for_update=True)
    current = await db.scalar(
        select(ProjectMember.role).where(
            ProjectMember.project_id == project.id, ProjectMember.user_id == user_id
        )
    )
    if current is not None:
        return project.id, current, False
    members = await db.scalar(select(func.count()).where(ProjectMember.project_id == project.id))
    if (members or 0) >= MAX_MEMBERS_PER_PROJECT:
        raise ProjectMemberLimitError(MAX_MEMBERS_PER_PROJECT)
    db.add(ProjectMember(project_id=project.id, user_id=user_id, role=invitation.role))
    invitation.use_count += 1
    await db.flush()
    return project.id, invitation.role, True


async def unpin_for_everyone(db: AsyncSession, project_id: uuid.UUID) -> None:
    """Unpin the project for every member: archiving takes it out of use."""
    await db.execute(
        update(ProjectMember).where(ProjectMember.project_id == project_id).values(pinned_at=None)
    )
