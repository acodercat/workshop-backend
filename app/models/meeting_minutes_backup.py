"""The minutes a save replaced, kept so the user can have them back
(:mod:`app.services.meeting.minutes_backup`)."""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class MeetingMinutesBackup(Base):
    """A meeting's minutes as they were before the user's last save, in the
    three languages Meeting keeps them in — one per user and meeting,
    replaced by each save. The meeting is Meeting's, so it is named by its
    remote id."""

    __tablename__ = "meeting_minutes_backup"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    # Meeting's id for it, without this deployment's ``meeting-`` prefix.
    meeting_id: Mapped[str] = mapped_column(String(520), primary_key=True)
    tc: Mapped[str] = mapped_column(Text, nullable=False)
    sc: Mapped[str] = mapped_column(Text, nullable=False)
    en: Mapped[str] = mapped_column(Text, nullable=False)
    # The header logo bound before the save, if any, restored alongside text.
    logo_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("meeting_logo.id", ondelete="SET NULL"), nullable=True
    )
    logo_alignment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # When the save that replaced them was made.
    replaced_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
