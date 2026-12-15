"""A member's skill put forward for a team, and what became of it.

Submitting copies the member's own skill — its bundle into the team's part
of storage, its listing onto this row — so what an admin reviews is exactly
what the team would get, whatever the author does to their skill after.
An admin's or owner's own submission is approved as it is made. Approving
puts the copy up as the team's skill of that name (``skill.origin = TEAM``),
in place of the one it had, so members keep their switches; rejecting
keeps the row, with the reviewer's note, for the author to read. A
withdrawn submission is deleted. Rules: ``app/services/team/skills.py``.

One submission of a name waits at a time in a team
(``uq_team_skill_submission_pending_name``): two would ask the reviewer to
pick between versions of one skill.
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
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.common.icon_name import ICON_NAME_MAX_LENGTH
from app.database import Base

REVIEW_NOTE_MAX_LENGTH = 500


class TeamSkillSubmissionStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class TeamSkillSubmission(Base):
    __tablename__ = "team_skill_submission"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    team_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("team.id", ondelete="CASCADE"), nullable=False
    )
    submitted_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    # The listing, as the author's skill had it when submitted.
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    icon: Mapped[str | None] = mapped_column(String(ICON_NAME_MAX_LENGTH), nullable=True)
    # The copy of the bundle; the team's skill takes it on approval.
    bundle_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    bundle_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[TeamSkillSubmissionStatus] = mapped_column(
        SAEnum(
            TeamSkillSubmissionStatus,
            name="team_skill_submission_status",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    # Why it was rejected; required then, and only then.
    review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_team_skill_submission_pending_name",
            "team_id",
            "name",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        # A team's submissions, newest first.
        Index("ix_team_skill_submission_team_id_created_at", "team_id", text("created_at DESC")),
        # Postgres does not index FK columns; deleting a ``user`` row runs a
        # reference check on each.
        Index("ix_team_skill_submission_submitted_by", "submitted_by"),
        Index("ix_team_skill_submission_reviewed_by", "reviewed_by"),
    )

    def __repr__(self) -> str:
        return f"<TeamSkillSubmission(id={self.id}, name={self.name!r}, status={self.status})>"
