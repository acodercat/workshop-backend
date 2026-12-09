"""A project's plan: its to-dos.

Any member reads them; editors add, change and delete them, while the
project is in use. Each edit carries the version the caller read
(``expected_version``), so two members editing one to-do do not silently
overwrite each other. The rules live in
:mod:`app.services.project.work_items`.
"""

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.models.project import Project
from app.models.project_activity import ProjectActivityAction
from app.models.project_member import ProjectRole
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.project import WorkItemCreate, WorkItemResponse, WorkItemUpdate
from app.services.project import (
    access as project_access,
    activity as project_activity,
    work_items as project_work_items,
)

router = APIRouter(tags=["projects"])


async def _editable(
    db: AsyncSession,
    user: User,
    project_id: uuid.UUID,
    *,
    open: bool = True,
    for_update: bool = False,
) -> Project:
    project, _ = await project_access.require_project(
        db,
        user_id=user.id,
        project_id=project_id,
        role=ProjectRole.EDITOR,
        open=open,
        for_update=for_update,
    )
    return project


@router.get("/projects/{project_id}/work-items")
async def list_work_items(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[WorkItemResponse]:
    """The project's to-dos, oldest first."""
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    items = await project_work_items.list_items(db, project.id)
    return [WorkItemResponse.model_validate(item) for item in items]


@router.post("/projects/{project_id}/work-items", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_work_item(
    request: Request,
    project_id: uuid.UUID,
    body: WorkItemCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> WorkItemResponse:
    """Add a to-do. Editors only; 403 ``project_work_item_limit`` at the
    per-project cap."""
    project = await _editable(db, current_user, project_id)
    item = await project_work_items.create(db, project.id, body)
    project_activity.record(
        db, project.id, current_user.id, ProjectActivityAction.WORK_ITEM_CREATED, item.title
    )
    await db.commit()
    return WorkItemResponse.model_validate(item)


@router.patch("/projects/{project_id}/work-items/{item_id}")
@limiter.limit("30/minute")
async def update_work_item(
    request: Request,
    project_id: uuid.UUID,
    item_id: uuid.UUID,
    body: WorkItemUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> WorkItemResponse:
    """Edit a to-do. Editors only; 409 ``project_work_item_changed`` when
    it was edited since ``expected_version``. An edit that changes nothing
    answers the to-do as it is."""
    project = await _editable(db, current_user, project_id)
    item = await project_work_items.get(db, project.id, item_id, for_update=True)
    if project_work_items.update(item, body):
        project_activity.record(
            db, project.id, current_user.id, ProjectActivityAction.WORK_ITEM_UPDATED, item.title
        )
        await db.commit()
        await db.refresh(item)
    return WorkItemResponse.model_validate(item)


@router.delete(
    "/projects/{project_id}/work-items/{item_id}", status_code=status.HTTP_204_NO_CONTENT
)
@limiter.limit("30/minute")
async def delete_work_item(
    request: Request,
    project_id: uuid.UUID,
    item_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Delete a to-do. The sessions started from it stay, and read as
    started directly. Editors only; allowed in an archived project, as
    removing a file is — archiving stops what is added, not what is taken
    out.

    Locks the project first, as starting a session from a to-do does, so a
    session cannot be pointed at a to-do deleted under it."""
    project = await _editable(db, current_user, project_id, open=False, for_update=True)
    item = await project_work_items.get(db, project.id, item_id)
    project_activity.record(
        db, project.id, current_user.id, ProjectActivityAction.WORK_ITEM_DELETED, item.title
    )
    await db.delete(item)
    await db.commit()
