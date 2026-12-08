"""Reading and writing a project's Connector configuration.

Mirrors :mod:`app.services.schedule.connectors`: the project is edited
through a dialog that submits the whole set, so there is only
:func:`replace`, no single-Connector add or remove.

Ownership is not checked here. It is validated where the configuration is
written (:func:`app.services.connector.ownership.require_owned_connectors`),
and again where it is spent: the session the client creates with these ids
re-reads every row at each enqueue and drops what is no longer this user's
or no longer connected.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.project_mcp_server import ProjectMCPServer


async def configured_ids(db: AsyncSession, project_id: uuid.UUID) -> list[int]:
    """The ``mcp_server`` ids this project starts its sessions with.

    Sorted, as the schedule's are: the table keeps no order, and an
    arbitrary one would make the response non-deterministic.
    """
    rows = await db.execute(
        select(ProjectMCPServer.mcp_server_id)
        .where(ProjectMCPServer.project_id == project_id)
        .order_by(ProjectMCPServer.mcp_server_id)
    )
    return list(rows.scalars())


async def configured_ids_by_project(
    db: AsyncSession, project_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[int]]:
    """:func:`configured_ids` for a page of projects, in one round trip.

    Projects with nothing configured are absent; callers read through
    ``.get(id, [])``.
    """
    if not project_ids:
        return {}
    rows = await db.execute(
        select(ProjectMCPServer.project_id, ProjectMCPServer.mcp_server_id)
        .where(ProjectMCPServer.project_id.in_(project_ids))
        .order_by(ProjectMCPServer.project_id, ProjectMCPServer.mcp_server_id)
    )
    by_project: dict[uuid.UUID, list[int]] = {}
    for project_id, mcp_server_id in rows:
        by_project.setdefault(project_id, []).append(mcp_server_id)
    return by_project


async def replace(db: AsyncSession, project_id: uuid.UUID, mcp_server_ids: list[int]) -> None:
    """Make *mcp_server_ids* the project's whole configuration.

    Core statements, so the delete provably precedes the insert (see
    :func:`app.services.schedule.connectors.replace`). Does not commit.
    """
    await db.execute(delete(ProjectMCPServer).where(ProjectMCPServer.project_id == project_id))
    if mcp_server_ids:
        await db.execute(
            insert(ProjectMCPServer),
            [
                {"project_id": project_id, "mcp_server_id": mcp_server_id}
                for mcp_server_id in mcp_server_ids
            ],
        )
