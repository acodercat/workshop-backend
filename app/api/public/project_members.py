"""A project's members, and the invitations that add them.

Owners manage both; any member reads the member list, and any member may
leave. Joining is by invitation link only: ``POST
/project-invitations/preview`` shows what it offers, ``…/accept`` joins,
each with the token in the body. The rules live in
:mod:`app.services.project.members`.

Changes to who is in a project lock the project row first, as every write
to what a project holds does (see ``app/models/project.py``), so two owners
demoting each other at once cannot leave it with none.
"""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.errors import ProjectInvitationNotFoundError, ProjectMemberNotFoundError
from app.models.project_activity import ProjectActivityAction
from app.models.project_member import ProjectRole
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.project import (
    ProjectInvitationAccepted,
    ProjectInvitationCreate,
    ProjectInvitationCreated,
    ProjectInvitationPreview,
    ProjectInvitationResponse,
    ProjectInvitationToken,
    ProjectMemberResponse,
    ProjectMemberUpdate,
)
from app.services.project import (
    access as project_access,
    activity as project_activity,
    members as project_members,
)

router = APIRouter(tags=["projects"])


@router.get("/projects/{project_id}/members")
async def list_project_members(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[ProjectMemberResponse]:
    """The project's members, owners first, then in the order they joined.
    Email addresses are for the owners, who manage the members; anyone else
    sees only their own."""
    project, caller = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    members = await project_members.list_members(db, project.id)
    if caller.role is ProjectRole.OWNER:
        return members
    return [
        member if member.user_id == current_user.id else member.model_copy(update={"email": None})
        for member in members
    ]


@router.patch("/projects/{project_id}/members/{user_id}")
@limiter.limit("30/minute")
async def update_project_member(
    request: Request,
    project_id: uuid.UUID,
    user_id: int,
    body: ProjectMemberUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectMemberResponse:
    """Give a member another role. Owners only; 409 ``project_last_owner``
    for the last owner stepping down. An owner stepping down has their
    unused invitation links revoked."""
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.OWNER,
        for_update=True,
    )
    found = await project_members.get_member(db, project.id, user_id)
    if found is None:
        raise ProjectMemberNotFoundError("Member not found.")
    member, user = found
    if member.role != body.role:
        await project_members.set_role(db, member, body.role)
        project_activity.record(
            db, project.id, current_user.id, ProjectActivityAction.MEMBER_ROLE_CHANGED, user.name
        )
    await db.commit()
    return project_members.member_response(member, user)


@router.delete("/projects/{project_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def remove_project_member(
    request: Request,
    project_id: uuid.UUID,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Take a member out of the project — an owner removing someone, or a
    member leaving (their own ``user_id``). 409 ``project_last_owner`` for
    the last owner. An owner's unused invitation links are revoked with
    them."""
    leaving = user_id == current_user.id
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.VIEWER if leaving else ProjectRole.OWNER,
        for_update=True,
    )
    found = await project_members.get_member(db, project.id, user_id)
    if found is None:
        raise ProjectMemberNotFoundError("Member not found.")
    member, user = found
    await project_members.remove(db, member)
    project_activity.record(
        db,
        project.id,
        current_user.id,
        ProjectActivityAction.MEMBER_LEFT if leaving else ProjectActivityAction.MEMBER_REMOVED,
        user.name,
    )
    await db.commit()


@router.get("/projects/{project_id}/invitations")
async def list_project_invitations(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[ProjectInvitationResponse]:
    """The project's latest invitations, active ones first. Owners only."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id, role=ProjectRole.OWNER
    )
    return await project_members.list_invitations(db, project.id)


@router.post("/projects/{project_id}/invitations", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def create_project_invitation(
    request: Request,
    project_id: uuid.UUID,
    body: ProjectInvitationCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectInvitationCreated:
    """Mint an invitation link for an editor or a viewer. Owners only; 403
    ``project_invitation_limit`` at the active-link cap. The token is in
    this answer and nowhere else."""
    project, _ = await project_access.require_project(
        db,
        user_id=current_user.id,
        project_id=project_id,
        role=ProjectRole.OWNER,
        for_update=True,
    )
    invitation, token = await project_members.create_invitation(
        db, project_id=project.id, role=body.role, created_by=current_user.id
    )
    await db.commit()
    return ProjectInvitationCreated(
        invitation=project_members.invitation_response(invitation, datetime.now(UTC)),
        token=token,
    )


@router.delete(
    "/projects/{project_id}/invitations/{invitation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def revoke_project_invitation(
    request: Request,
    project_id: uuid.UUID,
    invitation_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Revoke an invitation, so its link no longer works. Owners only; 404
    ``project_invitation_not_found`` for one the project does not have.
    Revoking one already used or revoked changes nothing."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id, role=ProjectRole.OWNER
    )
    invitation = await project_members.get_invitation(db, project.id, invitation_id)
    if invitation is None:
        raise ProjectInvitationNotFoundError("Invitation not found.")
    if invitation.revoked_at is None:
        invitation.revoked_at = func.now()
    await db.commit()


@router.post("/project-invitations/preview")
@limiter.limit("30/minute")
async def preview_project_invitation(
    request: Request,
    body: ProjectInvitationToken,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectInvitationPreview:
    """What an invitation link offers — the project, the role, who sent it —
    for the caller to decide before joining. 410
    ``project_invitation_invalid`` for one that cannot be used."""
    return await project_members.preview_invitation(db, token=body.token, user_id=current_user.id)


@router.post("/project-invitations/accept")
@limiter.limit("10/minute")
async def accept_project_invitation(
    request: Request,
    body: ProjectInvitationToken,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ProjectInvitationAccepted:
    """Join the project an invitation link is for. 410
    ``project_invitation_invalid`` for one that cannot be used, whoever
    opens it; 403 ``project_member_limit`` for a full project. A member
    already keeps their role and is not counted."""
    project_id, role, joined = await project_members.accept(
        db, token=body.token, user_id=current_user.id
    )
    if joined:
        project_activity.record(
            db, project_id, current_user.id, ProjectActivityAction.MEMBER_JOINED, current_user.name
        )
    await db.commit()
    return ProjectInvitationAccepted(project_id=project_id, role=role, joined=joined)
