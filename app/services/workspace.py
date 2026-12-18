"""Workspace helpers shared by the workspace and session endpoints."""

import uuid

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import WorkspaceNotFoundError
from app.models.session import Session
from app.models.workspace import Workspace
from app.schemas.workspace import WorkspaceResponse
from app.services.localized_text import DEFAULT_LOCALE, normalize_locale

_DEFAULT_WORKSPACE_NAMES: dict[str, str] = {
    "zh-HK": "預設工作區",
    "zh-CN": "默认工作区",
    "en-US": "Default Workspace",
}


def localized_workspace_name(workspace: Workspace, locale: str | None) -> str:
    """Resolve the display name of *workspace* for *locale*.

    An auto-created default workspace keeps ``name == ""`` in storage so its
    label follows the caller's UI language until the user explicitly renames it.
    """
    if workspace.is_default and not workspace.name:
        normalized = normalize_locale(locale)
        return _DEFAULT_WORKSPACE_NAMES.get(normalized, _DEFAULT_WORKSPACE_NAMES[DEFAULT_LOCALE])
    return workspace.name


def to_response(workspace: Workspace, locale: str | None, *, task_count: int) -> WorkspaceResponse:
    return WorkspaceResponse(
        id=workspace.id,
        name=localized_workspace_name(workspace, locale),
        is_default=workspace.is_default,
        task_count=task_count,
        created_at=workspace.created_at,
        updated_at=workspace.updated_at,
    )


def session_filter(workspace: Workspace) -> ColumnElement[bool]:
    """A legacy NULL belongs to its owner's default, never another project member's."""
    assigned = Session.workspace_id == workspace.id
    if workspace.is_default:
        assigned = or_(assigned, Session.workspace_id.is_(None))
    return and_(Session.user_id == workspace.user_id, assigned)


async def ensure_default_workspace(db: AsyncSession, user_id: int) -> Workspace:
    """Return *user_id*'s default workspace, creating it lazily if absent.

    Uses ``INSERT ... ON CONFLICT DO NOTHING`` against the partial unique index
    ``uq_workspace_user_default`` so concurrent first requests for the same
    user never race into an IntegrityError.
    """
    existing = await db.scalar(
        select(Workspace).where(Workspace.user_id == user_id, Workspace.is_default.is_(True))
    )
    if existing is not None:
        return existing

    stmt = (
        pg_insert(Workspace)
        .values(id=uuid.uuid4(), user_id=user_id, name="", is_default=True)
        .on_conflict_do_nothing(
            index_elements=[Workspace.user_id],
            index_where=Workspace.is_default.is_(True),
        )
    )
    await db.execute(stmt)
    await db.flush()
    workspace = await db.scalar(
        select(Workspace).where(Workspace.user_id == user_id, Workspace.is_default.is_(True))
    )
    assert workspace is not None
    return workspace


async def require_workspace(
    db: AsyncSession,
    *,
    user_id: int,
    workspace_id: uuid.UUID,
    for_update: bool = False,
) -> Workspace:
    """Return *workspace_id* iff it exists and belongs to *user_id*, else 404."""
    stmt = select(Workspace).where(Workspace.id == workspace_id, Workspace.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update()
    workspace = (await db.execute(stmt)).scalar_one_or_none()
    if workspace is None:
        raise WorkspaceNotFoundError("Workspace not found.")
    return workspace
