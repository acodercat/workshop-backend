"""Which project a caller may use, and for what.

Every surface that names a project — its own endpoints, the session
endpoints that create a session in one or move one into it, schedules, the
schedule dispatcher — asks here, so all of them answer the same way for a
project that is deleted, someone else's or not there. Like
:mod:`app.services.connector.ownership`.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ProjectArchivedError, ProjectNotFoundError, ProjectPermissionError
from app.models.project import Project
from app.models.project_member import ProjectMember, ProjectRole


async def require_project(
    db: AsyncSession,
    *,
    user_id: int,
    project_id: uuid.UUID,
    role: ProjectRole = ProjectRole.VIEWER,
    open: bool = False,
    for_update: bool = False,
) -> tuple[Project, ProjectMember]:
    """A live project the caller is a member of, with their membership.

    A project they are not a member of, a deleted one and a nonexistent one
    are the same :class:`~app.errors.ProjectNotFoundError`, so ids are not
    leaked. A member whose role is below ``role`` gets
    :class:`~app.errors.ProjectPermissionError`: they can see the project,
    so there is nothing to hide.

    ``open`` is for a write that puts something into the project — a
    session, a file, a to-do, a schedule's runs: an archived project keeps
    what it holds and takes nothing new until it is restored
    (:class:`~app.errors.ProjectArchivedError`).

    ``for_update`` takes the project's lock — the first step of every write
    that changes what the project holds (see ``app/models/project.py``).
    """
    query = (
        select(Project, ProjectMember)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(
            Project.id == project_id,
            Project.deleted_at.is_(None),
            ProjectMember.user_id == user_id,
        )
    )
    if for_update:
        query = query.with_for_update(of=Project)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise ProjectNotFoundError("Project not found.")
    project, member = row
    if for_update:
        # The membership was read under the snapshot taken before the lock was
        # waited for, so it may predate a demotion or removal committed
        # meanwhile; read it again now that the lock is held.
        member = await db.scalar(
            select(ProjectMember)
            .where(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if member is None:
            raise ProjectNotFoundError("Project not found.")
    if not member.role.allows(role):
        raise ProjectPermissionError(f"This needs the {role} role in the project.")
    if open and project.archived_at is not None:
        raise ProjectArchivedError("The project is archived.")
    return project, member
