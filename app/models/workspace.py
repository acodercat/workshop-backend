"""Workspaces — lightweight per-user folders that group sessions in the sidebar.

Every user has one default workspace (``is_default=True``), enforced by the
partial unique index ``uq_workspace_user_default``. Sessions created without
choosing a workspace — as well as historical sessions with ``workspace_id``
NULL — belong to the default workspace. Deleting a non-default workspace moves
its sessions back to the default workspace rather than discarding them.
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, Boolean, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class Workspace(Base):
    __tablename__ = "workspace"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    # Empty string on an auto-created default workspace means "use the
    # localized default name" until the user explicitly renames it.
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("false"),
        default=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_workspace_user_id", "user_id"),
        Index(
            "uq_workspace_user_default",
            "user_id",
            unique=True,
            postgresql_where=text("is_default IS TRUE"),
        ),
    )

    def __repr__(self) -> str:
        return f"<Workspace(id={self.id}, user_id={self.user_id}, is_default={self.is_default})>"
