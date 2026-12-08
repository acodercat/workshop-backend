"""What has been done to a project, and by whom — its 活动记录.

Append-only. A row stores *what kind* of change it was
(:class:`ProjectActivityAction`) and the name of what it touched
(``subject``: a to-do's title, a file's name, a member's name), not a
sentence: the client words it in the reader's language. ``subject`` is
copied at the time, so the record still reads after the thing is renamed
or deleted.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base

SUBJECT_MAX_LENGTH = 200


class ProjectActivityAction(StrEnum):
    PROJECT_CREATED = "project_created"
    PROJECT_UPDATED = "project_updated"
    PROJECT_ARCHIVED = "project_archived"
    PROJECT_RESTORED = "project_restored"
    WORK_ITEM_CREATED = "work_item_created"
    WORK_ITEM_UPDATED = "work_item_updated"
    WORK_ITEM_DELETED = "work_item_deleted"
    FILE_ADDED = "file_added"
    FILE_REMOVED = "file_removed"
    TASK_CREATED = "task_created"
    MEMBER_JOINED = "member_joined"
    MEMBER_ROLE_CHANGED = "member_role_changed"
    MEMBER_REMOVED = "member_removed"
    MEMBER_LEFT = "member_left"


class ProjectActivity(Base):
    __tablename__ = "project_activity"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    # Who did it; NULL once their account is gone, and the record stays.
    actor_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[ProjectActivityAction] = mapped_column(
        SAEnum(
            ProjectActivityAction,
            name="project_activity_action",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    subject: Mapped[str] = mapped_column(String(SUBJECT_MAX_LENGTH), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_project_activity_project_id_created_at", "project_id", text("created_at DESC")),
    )

    def __repr__(self) -> str:
        return f"<ProjectActivity(id={self.id}, action={self.action})>"
