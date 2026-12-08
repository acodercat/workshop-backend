"""Which MCP servers a project's new sessions start with on.

The project-level twin of :mod:`app.models.schedule_mcp_server`, and a
table for the same reason: these rows point at *live* ``mcp_server`` rows,
so ``ON DELETE CASCADE`` has to remove a deleted Connector from every
project that named it, which an id array cannot express.

A project's Connectors are a default, not a constraint. The client turns
them on when it creates a session in the project (``POST /sessions`` with
``connectors``), and from there the session's own ``session_mcp_server``
rows are what each turn reads — the owner can still switch one off for one
conversation. Changing the project's set therefore changes new sessions
only, not ones already running under it.

Order is not kept, matching the session and schedule tables.
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class ProjectMCPServer(Base):
    __tablename__ = "project_mcp_server"

    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("project.id", ondelete="CASCADE"),
        primary_key=True,
    )
    mcp_server_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("mcp_server.id", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    __table_args__ = (
        # The composite PK leads with ``project_id``, so it cannot serve the
        # ``ON DELETE CASCADE`` from ``mcp_server``; without this every
        # Connector deletion seq-scans.
        Index("ix_project_mcp_server_mcp_server_id", "mcp_server_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<ProjectMCPServer(project_id={self.project_id}, mcp_server_id={self.mcp_server_id})>"
        )
