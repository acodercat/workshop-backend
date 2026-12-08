"""Writing a project's activity record (``app/models/project_activity.py``).

One call per change, made by the endpoint that changes the project, in the
transaction that changes it: a change rolled back leaves no record of
itself. Nothing here commits.
"""

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project_activity import (
    SUBJECT_MAX_LENGTH,
    ProjectActivity,
    ProjectActivityAction,
)


def record(
    db: AsyncSession,
    project_id: uuid.UUID,
    actor_id: int,
    action: ProjectActivityAction,
    subject: str | None = None,
) -> None:
    """Add one entry. ``subject`` is cut to the column: it is a label for
    the reader, and a long title shortened is still that title."""
    db.add(
        ProjectActivity(
            project_id=project_id,
            actor_id=actor_id,
            action=action,
            subject=(subject or "")[:SUBJECT_MAX_LENGTH],
        )
    )
