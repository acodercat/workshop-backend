"""Who may use a project, and as what.

A project is shared by adding members. Every member reads everything the
project holds — its sessions (read-only, unless their own), files, plan,
members and activity. What else they may do is their :class:`ProjectRole`.
``project.user_id`` is the creator, kept as provenance only; it grants
nothing: the creator's access is their ``OWNER`` row here, like anyone's,
and the per-account cap counts ``OWNER`` rows.

**A session stays its creator's.** Members read one another's sessions but
never write to them, so whoever pays for a turn, and whose Connectors and
skills it runs with, is still the session's owner.

``pinned_at`` is per member: pinning sorts one person's sidebar, not the
project for everyone.

Removing a member deletes the row; there is no tombstone, since nothing
else points at it.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import TIMESTAMP, Enum as SAEnum, ForeignKey, Index, Integer, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class ProjectRole(StrEnum):
    """What a member may do, each role including the ones below it.

    - ``VIEWER`` — read the project.
    - ``EDITOR`` — also change what it holds: start sessions in it, add
      files and to-dos, edit its instructions, skills and Connectors.
    - ``OWNER`` — also manage it: members, invitations, archive, delete.
    """

    VIEWER = "VIEWER"
    EDITOR = "EDITOR"
    OWNER = "OWNER"

    def allows(self, needed: "ProjectRole") -> bool:
        return _RANKS[self] >= _RANKS[needed]


_RANKS = {ProjectRole.VIEWER: 0, ProjectRole.EDITOR: 1, ProjectRole.OWNER: 2}

project_role_enum = SAEnum(
    ProjectRole,
    name="project_role",
    values_callable=lambda cls: [member.value for member in cls],
)


class ProjectMember(Base):
    __tablename__ = "project_member"

    project_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("project.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[ProjectRole] = mapped_column(project_role_enum, nullable=False)
    # When this member pinned the project; NULL = not pinned. See
    # ``app/models/project.py`` for why pinning is not a change to it.
    pinned_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        # ``GET /projects`` starts from the caller: the projects they are a
        # member of. The primary key leads with ``project_id`` and cannot.
        Index("ix_project_member_user_id", "user_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<ProjectMember(project_id={self.project_id}, user_id={self.user_id}, "
            f"role={self.role})>"
        )
