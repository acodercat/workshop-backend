"""A user's meeting library: summary templates and terms.

**Templates** shape the minutes the model drafts: a title, ordered
sections, per-section guidance and options. The built-in templates are not
rows — they ship with the code (``app/services/meeting/data``) — and a
user's default may be either kind, so it is stored by id in
:class:`MeetingLibraryPreference` rather than as a flag on a row.

**Terms** are words recognition gets wrong — names, products, jargon — each
a correct spelling and the variants recognition hears instead
(:mod:`app.services.meeting.term_correction`).

Deleting a term or a personal template sets ``deleted_at`` and keeps the
row for the recycle bin. Live lists, correction and the term cap ignore
those rows; restoring clears the stamp, and only a permanent delete
removes the row.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base


class MeetingTemplate(Base):
    __tablename__ = "meeting_template"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    # Ordered section names. A list, not newline-joined text: a section
    # name containing a newline must not become two sections.
    sections: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    # ``tone``, ``missing``, ``instructions``, ``output_format``,
    # ``table_fields``, ``section_guidance`` (one per section). Validated by
    # :class:`~app.schemas.meeting_library.TemplateOptions` on every write.
    options: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default="{}")
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    # Set when the template is in the recycle bin. Live reads ignore it.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (Index("ix_meeting_template_user_updated", "user_id", "updated_at"),)


class MeetingLibraryPreference(Base):
    """Per-user library settings that are not part of any one item."""

    __tablename__ = "meeting_library_preference"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    # A personal template's UUID or a built-in's id. Not a foreign key for
    # that reason; a default that no longer resolves reads as unset.
    default_template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MeetingTerm(Base):
    """A term of the user's: a spelling once per user, and its variants."""

    __tablename__ = "meeting_term"
    # One live spelling per user. A trashed row may keep the same text while
    # the user adds it again; restoring then checks for a clash.
    __table_args__ = (
        Index(
            "uq_meeting_term_user_text",
            "user_id",
            "text",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    text: Mapped[str] = mapped_column(String(64), nullable=False)
    variants: Mapped[list[str]] = mapped_column(JSONB, nullable=False, server_default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    # Set when the term is in the recycle bin. Correction and the cap ignore it.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)


class MeetingLogo(Base):
    """A header logo image uploaded by a user or extracted when importing a
    summary template document.

    Stored in object storage under ``MEETING_LOGO_POLICY`` with the orphan tag
    until retained by saving a template or binding to a meeting's minutes.
    Rows are immutable once written so copies and historical minutes never
    break when a template replaces or removes its logo.
    """

    __tablename__ = "meeting_logo"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    file_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_type: Mapped[str] = mapped_column(String(64), nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    retained_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_meeting_logo_user_created", "user_id", "created_at"),)
