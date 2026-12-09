"""A project's plan: its to-dos.

Each to-do has a status, an optional assignee, priority, due date and
description, and tags. The
assignee is free text, not a member: work is often someone's outside the
app. A session started from a to-do points back at it
(``session.work_item_id``), which is how a project's tasks tell plan work
from the rest.

``version`` is bumped by every edit and checked by the next one
(``expected_version``), so two members editing one to-do do not silently
overwrite each other.
"""

import uuid
from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    Date,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class WorkItemStatus(StrEnum):
    TODO = "TODO"
    DOING = "DOING"
    REVIEW = "REVIEW"
    DONE = "DONE"
    CANCELLED = "CANCELLED"


class WorkItemPriority(StrEnum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    URGENT = "URGENT"


class ProjectWorkItem(Base):
    __tablename__ = "project_work_item"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[WorkItemStatus] = mapped_column(
        SAEnum(
            WorkItemStatus,
            name="work_item_status",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    assignee: Mapped[str | None] = mapped_column(String(100), nullable=True)
    priority: Mapped[WorkItemPriority] = mapped_column(
        SAEnum(
            WorkItemPriority,
            name="work_item_priority",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_project_work_item_project_id", "project_id", "created_at"),)

    def __repr__(self) -> str:
        return f"<ProjectWorkItem(id={self.id}, project_id={self.project_id})>"
