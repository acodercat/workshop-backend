"""Meetings a user has linked as being about the same matter
(:mod:`app.services.meeting.matters`)."""

from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class MeetingMatter(Base):
    """A matter the user follows across meetings, named as they confirmed
    it — one name once per user, so linking under a name joins the matter
    that already has it."""

    __tablename__ = "meeting_matter"
    __table_args__ = (UniqueConstraint("user_id", "title", name="uq_meeting_matter_user_title"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class MeetingMatterMember(Base):
    """A meeting in a matter. The meeting is Meeting's, so it is named by
    its remote id; its title and time are kept as they were when it was
    linked (and as the user renames it here), so the matter can be listed
    without asking Meeting for each one."""

    __tablename__ = "meeting_matter_member"
    __table_args__ = (Index("ix_meeting_matter_member_meeting_id", "meeting_id"),)

    matter_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("meeting_matter.id", ondelete="CASCADE"), primary_key=True
    )
    # Meeting's id for it, without this deployment's ``meeting-`` prefix.
    meeting_id: Mapped[str] = mapped_column(String(520), primary_key=True)
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    time: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    added_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
