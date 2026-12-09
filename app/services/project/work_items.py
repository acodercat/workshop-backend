"""A project's to-dos (``app/models/project_work_item.py``).

Nothing here commits; the caller owns the transaction.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    ProjectWorkItemChangedError,
    ProjectWorkItemLimitError,
    ProjectWorkItemNotFoundError,
)
from app.models.project_work_item import ProjectWorkItem, WorkItemStatus
from app.schemas.project import WorkItemCreate, WorkItemUpdate

# Per-project cap. Bounds the rows, and lets the client read a project's
# whole plan in one request.
MAX_WORK_ITEMS_PER_PROJECT = 500


async def list_items(db: AsyncSession, project_id: uuid.UUID) -> list[ProjectWorkItem]:
    """The project's to-dos, oldest first: a plan reads in the order it was
    written down."""
    rows = await db.scalars(
        select(ProjectWorkItem)
        .where(ProjectWorkItem.project_id == project_id)
        .order_by(ProjectWorkItem.created_at, ProjectWorkItem.id)
    )
    return list(rows)


async def get(
    db: AsyncSession, project_id: uuid.UUID, item_id: uuid.UUID, *, for_update: bool = False
) -> ProjectWorkItem:
    query = select(ProjectWorkItem).where(
        ProjectWorkItem.id == item_id, ProjectWorkItem.project_id == project_id
    )
    if for_update:
        query = query.with_for_update()
    item = await db.scalar(query)
    if item is None:
        raise ProjectWorkItemNotFoundError("To-do not found.")
    return item


async def create(db: AsyncSession, project_id: uuid.UUID, body: WorkItemCreate) -> ProjectWorkItem:
    """Add a to-do. Race-acceptable against the cap, like the per-account
    project cap: two concurrent adds could put a project one over."""
    count = await db.scalar(select(func.count()).where(ProjectWorkItem.project_id == project_id))
    if (count or 0) >= MAX_WORK_ITEMS_PER_PROJECT:
        raise ProjectWorkItemLimitError(MAX_WORK_ITEMS_PER_PROJECT)
    item = ProjectWorkItem(
        project_id=project_id,
        title=body.title,
        status=body.status,
        assignee=(body.assignee or "").strip() or None,
        priority=body.priority,
        due_date=body.due_date,
        description=(body.description or "").strip() or None,
        tags=body.tags,
        version=1,
    )
    db.add(item)
    await db.flush()
    await db.refresh(item)
    return item


def update(item: ProjectWorkItem, body: WorkItemUpdate) -> bool:
    """Apply an edit to a to-do the caller has locked; whether it changed
    anything. An edit that changes nothing leaves the version alone, so it
    cannot refuse someone else's next save. Raises
    :class:`~app.errors.ProjectWorkItemChangedError` when someone else
    edited it since the caller read it."""
    if item.version != body.expected_version:
        raise ProjectWorkItemChangedError("The to-do was changed since it was read.")
    changes = {
        "title": body.title,
        "status": body.status,
        "assignee": None if body.assignee is None else body.assignee.strip() or None,
        "priority": body.priority,
        "due_date": body.due_date,
        "description": None if body.description is None else body.description.strip() or None,
        "tags": body.tags,
    }
    # A date has no empty value to clear it with, so a null given clears it.
    given = {
        name: value
        for name, value in changes.items()
        if getattr(body, name) is not None or (name == "due_date" and name in body.model_fields_set)
    }
    changed = {name: value for name, value in given.items() if getattr(item, name) != value}
    for name, value in changed.items():
        setattr(item, name, value)
    if changed:
        item.version += 1
    return bool(changed)


def start(item: ProjectWorkItem) -> bool:
    """A task was started from a to-do the caller has locked: one still to
    do is now being done. Any other status is the members' own call and
    stays — a task started from a to-do in review is a follow-up, not a
    reason to move it back. Returns whether it moved."""
    if item.status != WorkItemStatus.TODO:
        return False
    item.status = WorkItemStatus.DOING
    item.version += 1
    return True
