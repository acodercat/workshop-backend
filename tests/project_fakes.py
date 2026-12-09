"""Rows and a database fake for project tests.

:func:`access_db` answers :func:`app.services.project.access.require_project`
with one project and membership, so tests run the real permission check
rather than mocking it out.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from app.models.project import Project
from app.models.project_member import ProjectMember, ProjectRole

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def project_row(**fields: Any) -> Project:
    defaults: dict[str, Any] = {
        "id": uuid4(),
        "user_id": 7,
        "name": "p",
        "instructions": "",
        "icon": None,
        "skills": [],
        "experts": [],
        "created_at": NOW,
        "updated_at": NOW,
        "archived_at": None,
        "deleted_at": None,
    }
    return Project(**(defaults | fields))


def member_of(
    project: Project, role: ProjectRole, *, user_id: int = 7, pinned_at: datetime | None = None
) -> ProjectMember:
    return ProjectMember(
        project_id=project.id, user_id=user_id, role=role, pinned_at=pinned_at, created_at=NOW
    )


def access_db(
    project: Project | None,
    member: ProjectMember | None = None,
    *,
    refresh: Callable[[Any], Awaitable[None]] | None = None,
) -> MagicMock:
    """A session whose every ``execute`` is the access check's lookup:
    ``(project, member)``, or nothing for a non-member; ``scalar`` is the
    membership read again under the lock."""
    row = None if project is None else (project, member)
    result = MagicMock(one_or_none=MagicMock(return_value=row))
    return MagicMock(
        execute=AsyncMock(return_value=result),
        scalar=AsyncMock(return_value=member),
        commit=AsyncMock(),
        refresh=refresh or AsyncMock(),
        add=MagicMock(),
    )
