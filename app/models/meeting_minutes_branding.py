"""Per-meeting minutes header branding (logo + alignment), stored locally
since Meeting hosts only plain-text minutes."""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class MeetingMinutesBranding(Base):
    """The header logo bound to a hosted meeting's minutes for one user.

    The meeting is Meeting's, so it is named by its remote id without the
    ``meeting-`` prefix (mirroring :class:`MeetingMinutesBackup`).
    """

    __tablename__ = "meeting_minutes_branding"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    meeting_id: Mapped[str] = mapped_column(String(520), primary_key=True)
    logo_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("meeting_logo.id", ondelete="SET NULL"), nullable=True
    )
    logo_alignment: Mapped[str] = mapped_column(String(16), nullable=False, server_default="left")
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
