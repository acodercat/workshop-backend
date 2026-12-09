"""A favorite taken off while its meeting is in the recycle bin, so restore
can put it back (:mod:`app.services.meeting.trash_favorite`)."""

from sqlalchemy import ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class MeetingTrashFavorite(Base):
    """One per user and meeting. The row existing is the whole record: the
    meeting was favorited when it was trashed. The meeting is Meeting's, so
    it is named by its remote id."""

    __tablename__ = "meeting_trash_favorite"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    # Meeting's id for it, without this deployment's ``meeting-`` prefix.
    meeting_id: Mapped[str] = mapped_column(String(520), primary_key=True)
