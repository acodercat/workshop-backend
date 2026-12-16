"""Who is in a team, and as what.

Every member sees the team: its members, files and skills. What else they
may do is their :class:`TeamRole`. A team has exactly one owner; the role
is transferred, and the previous owner becomes an admin.

Members are added directly, by the email of an account that already exists,
or join through an invitation link (``app/models/team_invitation.py``); the
rules are ``app/services/team/members.py``. Removing a member deletes the
row: nothing else points at it.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import TIMESTAMP, Enum as SAEnum, ForeignKey, Index, Integer, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class TeamRole(StrEnum):
    """What a member may do, each role including the ones below it.

    - ``MEMBER`` — see the team, add files, use its skills.
    - ``ADMIN`` — also look after what it shares: remove anyone's file,
      review the skills members put forward.
    - ``OWNER`` — also manage the team itself: its members, their roles,
      its name, and deleting it.
    """

    MEMBER = "MEMBER"
    ADMIN = "ADMIN"
    OWNER = "OWNER"

    def allows(self, needed: "TeamRole") -> bool:
        return _RANKS[self] >= _RANKS[needed]


_RANKS = {TeamRole.MEMBER: 0, TeamRole.ADMIN: 1, TeamRole.OWNER: 2}

team_role_enum = SAEnum(
    TeamRole,
    name="team_role",
    values_callable=lambda cls: [member.value for member in cls],
)


class TeamMember(Base):
    __tablename__ = "team_member"

    team_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("team.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[TeamRole] = mapped_column(team_role_enum, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        # ``GET /teams`` starts from the caller: the teams they are in. The
        # primary key leads with ``team_id`` and cannot.
        Index("ix_team_member_user_id", "user_id"),
        # One owner per team. Transfer demotes the current owner before
        # promoting the next, because this index is checked per row.
        Index(
            "uq_team_member_one_owner",
            "team_id",
            unique=True,
            postgresql_where=text("role = 'OWNER'"),
        ),
    )

    def __repr__(self) -> str:
        return f"<TeamMember(team_id={self.team_id}, user_id={self.user_id}, role={self.role})>"
