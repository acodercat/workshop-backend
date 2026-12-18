"""Teams — a group of people sharing a library and skills.

Membership is ``app/models/team_member.py``: every member sees what the team
shares, and their role says what else they may do. Unlike a project, a team
holds no sessions: what a member does with the team's files and skills
happens in their own conversations.

Only a user an operator has let create teams (``user.can_create_teams``)
may start one; anyone may be added to one.

Soft-deleted, like ``project``. ``created_by`` is provenance only and grants
nothing: the creator's access is their ``OWNER`` row in ``team_member``.

**The row is the team's lock.** Every change to who is in a team takes
``FOR UPDATE`` on this row first, so a transfer and another membership
change cannot pass each other, and the team cannot be left without its
one owner.
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base

TEAM_NAME_MAX_LENGTH = 255


class Team(Base):
    __tablename__ = "team"

    # A UUID, like ``project.id``: it is the id in ``/teams/{id}``, and a
    # sequence would let anyone count other people's teams.
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(TEAM_NAME_MAX_LENGTH), nullable=False)
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # Archiving suspends access without deleting the team or its contents.
    archived_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # Postgres does not index FK columns; deleting a ``user`` row runs a
        # reference check on this one.
        Index("ix_team_created_by", "created_by"),
    )

    def __repr__(self) -> str:
        return f"<Team(id={self.id}, name={self.name!r})>"
