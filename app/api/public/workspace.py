"""Workspace CRUD — per-user task folders in the sidebar.

Every user has one default workspace (``is_default=True``) created lazily on
first list or session creation. Sessions created without a workspace belong to
it, and deleting a non-default workspace moves its sessions back to the default
workspace rather than deleting them.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.errors import DefaultWorkspaceDeleteError, WorkspaceLimitError
from app.models.session import Session
from app.models.user import User
from app.models.workspace import Workspace
from app.rate_limit import limiter
from app.schemas.workspace import WorkspaceCreate, WorkspaceResponse, WorkspaceUpdate
from app.services import workspace as workspace_service

router = APIRouter(tags=["workspaces"])

# Per-user cap on workspaces (default workspace included). Bounds rows and
# keeps the sidebar tree and workspace picker fast in one unpaginated request.
_MAX_WORKSPACES_PER_USER = 50


async def _task_count(db: AsyncSession, workspace: Workspace) -> int:
    stmt = (
        select(func.count())
        .select_from(Session)
        .where(Session.deleted_at.is_(None), workspace_service.session_filter(workspace))
    )
    return (await db.execute(stmt)).scalar_one()


@router.get("/workspaces")
async def list_workspaces(
    locale: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[WorkspaceResponse]:
    """List the caller's workspaces, default first. Counts include all owned
    non-deleted sessions, including pins, IM and unassigned tasks (default).
    """
    default = await workspace_service.ensure_default_workspace(db, current_user.id)
    stmt = (
        select(Workspace, func.count(Session.id))
        .outerjoin(
            Session,
            and_(
                Session.user_id == current_user.id,
                Session.deleted_at.is_(None),
                func.coalesce(Session.workspace_id, default.id) == Workspace.id,
            ),
        )
        .where(Workspace.user_id == current_user.id)
        .group_by(Workspace.id)
        .order_by(Workspace.is_default.desc(), Workspace.created_at.asc(), Workspace.id.asc())
    )
    rows = (await db.execute(stmt)).tuples().all()
    await db.commit()
    return [workspace_service.to_response(row, locale, task_count=count) for row, count in rows]


@router.post("/workspaces", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_workspace(
    request: Request,
    body: WorkspaceCreate,
    locale: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> WorkspaceResponse:
    """Create a workspace. The limit of 50 includes the default workspace."""
    # PostgreSQL FOR NO KEY UPDATE serializes creates per owner, without
    # blocking foreign-key checks from a concurrent first session. Count in
    # a separate statement after the lock, held until the insert commits.
    await db.execute(
        select(User.id).where(User.id == current_user.id).with_for_update(key_share=True)
    )
    await workspace_service.ensure_default_workspace(db, current_user.id)
    total = await db.scalar(
        select(func.count(Workspace.id)).where(Workspace.user_id == current_user.id)
    )
    if total is not None and total >= _MAX_WORKSPACES_PER_USER:
        raise WorkspaceLimitError(_MAX_WORKSPACES_PER_USER)
    workspace = Workspace(
        user_id=current_user.id,
        name=body.name,
        is_default=False,
    )
    db.add(workspace)
    await db.commit()
    await db.refresh(workspace)
    return workspace_service.to_response(workspace, locale, task_count=0)


@router.get("/workspaces/{workspace_id}")
async def get_workspace(
    workspace_id: uuid.UUID,
    locale: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> WorkspaceResponse:
    workspace = await workspace_service.require_workspace(
        db, user_id=current_user.id, workspace_id=workspace_id
    )
    return workspace_service.to_response(
        workspace, locale, task_count=await _task_count(db, workspace)
    )


@router.patch("/workspaces/{workspace_id}")
@limiter.limit("30/minute")
async def update_workspace(
    request: Request,
    workspace_id: uuid.UUID,
    body: WorkspaceUpdate,
    locale: Annotated[str | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> WorkspaceResponse:
    """Rename a workspace."""
    workspace = await workspace_service.require_workspace(
        db, user_id=current_user.id, workspace_id=workspace_id, for_update=True
    )
    workspace.name = body.name
    task_count = await _task_count(db, workspace)
    await db.commit()
    await db.refresh(workspace)
    return workspace_service.to_response(workspace, locale, task_count=task_count)


@router.delete("/workspaces/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_workspace(
    request: Request,
    workspace_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> Response:
    """Delete a non-default workspace and move its sessions to the default workspace."""
    workspace = await workspace_service.require_workspace(
        db, user_id=current_user.id, workspace_id=workspace_id, for_update=True
    )
    if workspace.is_default:
        raise DefaultWorkspaceDeleteError("The default workspace cannot be deleted.")

    default_ws = await workspace_service.ensure_default_workspace(db, current_user.id)
    # Preserve each session's updated_at: reassigning on workspace delete is
    # not activity and must not reshuffle recent order.
    await db.execute(
        update(Session)
        .where(Session.user_id == current_user.id, Session.workspace_id == workspace.id)
        .values(workspace_id=default_ws.id, updated_at=Session.updated_at)
    )
    await db.delete(workspace)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
