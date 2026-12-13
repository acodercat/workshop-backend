"""Links that add someone to a team.

An owner mints one for a role; everyone who opens it, signed in, joins the
team as that role — the way to add people who have no account yet, since
adding by email needs one. Unlike a project's it is not single use: one
link is sent to a group. So it is a bearer credential anyone it is
forwarded to holds, and is bounded by :data:`INVITATION_LIFETIME` and by
its owner revoking it.

Only the token's SHA-256 is stored: the row alone cannot be replayed. The
status the client sees is derived — revoked, expired, else active — so
nothing has to flip it when time passes.
"""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.models.team_member import TeamRole, team_role_enum

INVITATION_LIFETIME = timedelta(hours=72)


class TeamInvitation(Base):
    __tablename__ = "team_invitation"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("team.id", ondelete="CASCADE"), nullable=False
    )
    # Hex SHA-256 of the token in the link.
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # ``MEMBER`` or ``ADMIN``: owners are made from members.
    role: Mapped[TeamRole] = mapped_column(team_role_enum, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    # How many joined through it; someone already in does not count.
    use_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    revoked_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_team_invitation_team_id", "team_id", "created_at"),)

    def __repr__(self) -> str:
        return f"<TeamInvitation(id={self.id}, team_id={self.team_id})>"
