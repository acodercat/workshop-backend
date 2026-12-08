"""A project's activity record, newest first. Any member reads it; it is
written by the endpoints that change the project
(:mod:`app.services.project.activity`)."""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db
from app.auth import authenticate_and_get_user
from app.common.pagination import paginate
from app.models.project_activity import ProjectActivity
from app.models.user import User
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.project import ProjectActivityResponse
from app.services.project import access as project_access

router = APIRouter(tags=["projects"])


@router.get("/projects/{project_id}/activity")
async def list_project_activity(
    project_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[ProjectActivityResponse]:
    project, _ = await project_access.require_project(
        db, user_id=current_user.id, project_id=project_id
    )
    in_project = ProjectActivity.project_id == project.id
    query = (
        select(ProjectActivity, User.name)
        .outerjoin(User, User.id == ProjectActivity.actor_id)
        .where(in_project)
        .order_by(ProjectActivity.created_at.desc(), ProjectActivity.id.desc())
    )
    total = await db.scalar(select(func.count(ProjectActivity.id)).where(in_project)) or 0
    rows = (await db.execute(paginate(query, page, page_size))).tuples().all()
    return PaginatedResponse(
        items=[
            ProjectActivityResponse(
                id=activity.id,
                action=activity.action,
                subject=activity.subject,
                actor_id=activity.actor_id,
                actor_name=actor_name,
                created_at=activity.created_at,
            )
            for activity, actor_name in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )
