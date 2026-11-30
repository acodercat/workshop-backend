"""The topics of a hosted meeting, as this deployment's model analysed them
for a user (:mod:`app.services.meeting.topics`)."""

from datetime import datetime
from typing import Any

from sqlalchemy import TIMESTAMP, ForeignKey, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class MeetingTopicAnalysis(Base):
    """One user's analysis of one meeting, replaced when it is redone. The
    meeting is Meeting's, so it is named by its remote id, not a key."""

    __tablename__ = "meeting_topic_analysis"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    # Meeting's id for it, without this deployment's ``meeting-`` prefix.
    meeting_id: Mapped[str] = mapped_column(String(520), primary_key=True)
    # The minutes language it is written in: ``tc``, ``sc`` or ``en``.
    language: Mapped[str] = mapped_column(String(2), nullable=False)
    # :class:`app.schemas.meeting.Topic` items, in the order discussed.
    topics: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
