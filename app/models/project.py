"""Projects — a named group of sessions, with shared files and instructions.

Shared by membership (``app/models/project_member.py``): every member reads
the project, and their role says what else they may do.

A session belongs to at most one project (``session.project_id``). Every
session in a project runs under its instructions and sees its files
(``project_file``); the worker reads both when it claims the session's turn.

Soft-deleted like ``session``. Deleting a project moves its sessions out
(``session.project_id`` set to NULL) rather than deleting them: dropping a
grouping is not the same as discarding the conversations in it. So a live
session never points at a deleted project, and no reader of
``session.project_id`` has to join this table to ask.

**``updated_at`` tracks the project, not its sessions' traffic.** It moves
when the project itself changes — a rename, new instructions, a file added
or removed, a session created in it or moved into it — and not when a
message is sent in one of its sessions. That keeps the list ordered by
what its members did to the project, and keeps every enqueue from writing
and locking a second row. Nor when a session is moved *out*: that is done
from the session, and takes no lock on the project it leaves. Writes to
``project_file`` or ``session`` do not fire this row's ``onupdate``, so
those paths set it explicitly.

**The row is the project's lock.** Every write that changes which sessions
or files belong to a project — deleting it, creating or moving a session
into it, adding or removing a file — takes ``FOR UPDATE`` on this row
first, and only then touches ``session`` rows. One order everywhere, and
enqueue never locks a project, so the order cannot form a cycle.
"""

import uuid
from datetime import datetime

from sqlalchemy import TIMESTAMP, ForeignKey, Index, Integer, String, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.common.icon_name import ICON_NAME_MAX_LENGTH
from app.database import Base


class Project(Base):
    __tablename__ = "project"

    # A UUID, like ``session.id``: it is the id in ``/projects/{id}``, and a
    # sequence would let anyone count other users' projects.
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # The creator, kept as provenance. Grants nothing: access is
    # ``project_member``, and the per-account cap counts OWNER memberships.
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # What every session in the project runs under, verbatim. Empty when the
    # owner has written none. Its length cap is the API's, not the column's.
    instructions: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    # The icon the client draws for the project, by name (see
    # ``app.common.icon_name``); NULL until the owner picks one, and the
    # client draws its default.
    icon: Mapped[str | None] = mapped_column(String(ICON_NAME_MAX_LENGTH), nullable=True)
    # Skill *names* every turn in the project carries, on top of the turn's
    # own picks — the shape ``schedule.skills`` stores, and re-resolved the
    # same way at each enqueue (``filter_invokable_skills``), so a skill
    # retired or deleted since drops out with no write here. The project's
    # Connectors are ``project_mcp_server``: a default for new sessions, not
    # something every turn carries (see that module).
    skills: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        default=list,
    )
    # Expert ids a member picks from when starting a task in the project:
    # a shortlist, not something a turn carries — a session runs under one
    # expert at most, chosen when it starts. One retired since stays listed
    # and is shown as unavailable, as a skill would be.
    experts: Mapped[list[int]] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
        default=list,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # When an owner archived the project; NULL = in use. An archived
    # project keeps everything it holds and its sessions stay where they
    # are, but nothing new goes into it — no session created or moved in,
    # no file added, no schedule run in it — until it is restored
    # (``access.require_project(open=True)``). Archiving unpins it for every
    # member, and is no more a change to the project than pinning, so
    # ``updated_at`` stays.
    archived_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # Soft-delete tombstone. NULL = live.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # Postgres does not auto-index FK columns; deleting a ``user`` row
        # runs a reference check on this one.
        Index("ix_project_user_id", "user_id"),
    )

    def __repr__(self) -> str:
        return f"<Project(id={self.id}, user_id={self.user_id})>"
