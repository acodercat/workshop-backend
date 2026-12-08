"""A project's members, and the invitations that add them.

Who may do what is :mod:`app.services.project.access`; this module changes
who is in the project. Every change that could leave a project without an
owner runs on a project row the endpoint has locked ``FOR UPDATE``, so two
owners demoting each other at once cannot both pass the check. Nothing here
commits; the caller owns the transaction.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.errors import ProjectInvitationInvalidError, ProjectLastOwnerError
from app.models.project import Project
from app.models.project_invitation import INVITATION_LIFETIME, ProjectInvitation
from app.models.project_member import ProjectMember, ProjectRole
from app.models.user import User
from app.schemas.project import (
    InvitationStatus,
    ProjectInvitationResponse,
    ProjectMemberResponse,
)

# What the invitation history shows. Older ones are spent or expired, and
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
    """Revoke the unused invitations ``member`` created: a link is an owner
    vouching for whoever holds it, and they no longer can."""
    await db.execute(
        update(ProjectInvitation)
        .where(
            ProjectInvitation.project_id == member.project_id,
            ProjectInvitation.created_by == member.user_id,
            ProjectInvitation.accepted_at.is_(None),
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
    if invitation.accepted_at is not None:
        return InvitationStatus.ACCEPTED
    if invitation.revoked_at is not None:
        return InvitationStatus.REVOKED
    if invitation.expires_at <= now:
        return InvitationStatus.EXPIRED
    return InvitationStatus.PENDING


def invitation_response(
    invitation: ProjectInvitation, accepted_by_name: str | None, now: datetime
) -> ProjectInvitationResponse:
    return ProjectInvitationResponse(
        id=invitation.id,
        role=invitation.role,
        status=invitation_status(invitation, now),
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        accepted_by_name=accepted_by_name,
    )


async def create_invitation(
    db: AsyncSession, *, project_id: uuid.UUID, role: ProjectRole, created_by: int
) -> tuple[ProjectInvitation, str]:
    """A new single-use invitation, and its token — the only time the token
    exists outside the link."""
    token = secrets.token_urlsafe(32)
    invitation = ProjectInvitation(
        project_id=project_id,
        token_hash=_token_hash(token),
        role=role,
        created_by=created_by,
        expires_at=datetime.now(UTC) + INVITATION_LIFETIME,
    )
    db.add(invitation)
    await db.flush()
    await db.refresh(invitation)
    return invitation, token


async def list_invitations(
    db: AsyncSession, project_id: uuid.UUID
) -> list[ProjectInvitationResponse]:
    """The project's latest invitations, newest first."""
    accepter = aliased(User)
    rows = await db.execute(
        select(ProjectInvitation, accepter.name)
        .outerjoin(accepter, accepter.id == ProjectInvitation.accepted_by)
        .where(ProjectInvitation.project_id == project_id)
        .order_by(ProjectInvitation.created_at.desc())
        .limit(_INVITATIONS_SHOWN)
    )
    now = datetime.now(UTC)
    return [invitation_response(invitation, name, now) for invitation, name in rows.tuples()]


async def get_invitation(
    db: AsyncSession, project_id: uuid.UUID, invitation_id: uuid.UUID
) -> ProjectInvitation | None:
    return await db.scalar(
        select(ProjectInvitation).where(
            ProjectInvitation.id == invitation_id, ProjectInvitation.project_id == project_id
        )
    )


async def accept(
    db: AsyncSession, *, token: str, user_id: int
) -> tuple[uuid.UUID, ProjectRole, bool]:
    """Join the project an invitation is for: its id, the caller's role in
    it, and whether they joined just now.

    Raises :class:`~app.errors.ProjectInvitationInvalidError` for a token
    that is unknown, used, revoked or expired, or for a deleted project —
    whoever opens it. Someone already a member keeps their role (a link is
    not a way to lower anyone), and the invitation stays unused, so whoever
    it was meant for can still open it.

    Locks the invitation, so two people opening one link at once cannot
    both join; the insert does nothing on a membership that already exists,
    so the same person joining twice at once (two links) cannot fail on
    the key either.
    """
    row = (
        await db.execute(
            select(ProjectInvitation, Project)
            .join(Project, Project.id == ProjectInvitation.project_id)
            .where(
                ProjectInvitation.token_hash == _token_hash(token),
                Project.deleted_at.is_(None),
            )
            .with_for_update(of=ProjectInvitation)
        )
    ).one_or_none()
    if row is None:
        raise ProjectInvitationInvalidError("The invitation cannot be used.")
    invitation, project = row[0], row[1]
    if invitation_status(invitation, datetime.now(UTC)) != InvitationStatus.PENDING:
        raise ProjectInvitationInvalidError("The invitation cannot be used.")
    joined = await db.scalar(
        insert(ProjectMember)
        .values(project_id=project.id, user_id=user_id, role=invitation.role)
        .on_conflict_do_nothing(index_elements=["project_id", "user_id"])
        .returning(ProjectMember.role)
    )
    if joined is None:
        # Already a member: the conflicting row is committed by now (the
        # insert waits out an open one), so this statement sees it.
        existing = await db.execute(
            select(ProjectMember.role).where(
                ProjectMember.project_id == project.id, ProjectMember.user_id == user_id
            )
        )
        return project.id, existing.scalar_one(), False
    invitation.accepted_by = user_id
    invitation.accepted_at = func.now()
    await db.flush()
    return project.id, joined, True


async def unpin_for_everyone(db: AsyncSession, project_id: uuid.UUID) -> None:
    """Unpin the project for every member: archiving takes it out of use."""
    await db.execute(
        update(ProjectMember).where(ProjectMember.project_id == project_id).values(pinned_at=None)
    )
