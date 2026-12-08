"""Links that add someone to a project.

An owner mints one for a role; whoever opens it first, signed in, joins
the project as that role. Single use and valid for
:data:`INVITATION_LIFETIME`, because the link is a bearer credential sent
over whatever channel the owner chose — a chat, an email.

Only the token's SHA-256 is stored: the row alone cannot be replayed, so a
database read does not hand out access. The status the client sees is
derived — accepted, revoked, expired, else pending — so nothing has to
flip it when time passes.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.models.project_member import ProjectRole, project_role_enum

INVITATION_LIFETIME = timedelta(hours=72)


class ProjectInvitation(Base):
    __tablename__ = "project_invitation"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    # Hex SHA-256 of the token in the link.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    role: Mapped[ProjectRole] = mapped_column(project_role_enum, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    accepted_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    accepted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_project_invitation_project_id", "project_id", "created_at"),)

    def __repr__(self) -> str:
        return f"<ProjectInvitation(id={self.id}, project_id={self.project_id})>"
