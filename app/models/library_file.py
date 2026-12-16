"""Files in personal, team and platform libraries.

A library file is one the user chose to keep — uploaded on the library's
page, or saved from a session or a meeting — as against the files that pile up in
sessions on their own. Rows reference a stored object by ``file_key`` rather
than copying it, as ``session_files`` and ``project_file`` do: the object
is stored once and may be bound many times, and nothing deletes it, so a
file saved from a session outlives that session.

**One live row per name.** Each library has its own unique index. A
personal or team save may explicitly replace the previous file by
soft-deleting it in the same transaction. A rename never replaces.

``user_id`` is the uploader for personal and team files. The upload quota and ``assert_files_owned_by``
both read this table by owner and by key
(``app/services/session/files.py``).

Only platform files can be published. Library managers share them;
``platform_uploader_id`` attributes the upload, not ownership. A platform file without
``published_at`` is a draft, never a user's private file. A platform upload
keeps its one registration even after a rename or soft deletion.

A **team's** file (``team_id``) is in the team's library rather than its
uploader's: every member of the live team may open it and reference it,
and its uploader or a team admin changes it (``app/api/public/team_files.py``).
``user_id`` is still whoever added it — the key is theirs and counts against
their quota. The team has its own one live file per name; a team file is
never published, and is never read into a glossary (the worker's glossary
rule knows only a file's owner and the public library). Deleting the team
deletes its files.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Boolean,
    CheckConstraint,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    exists,
    text,
)
from sqlalchemy.orm import Mapped, column_property, mapped_column
from sqlalchemy.sql import func

from app.common.file_kind import file_kind_case
from app.database import Base
from app.models.glossary import Glossary


class LibraryFileOrigin(StrEnum):
    """Where a library file came from.

    - ``UPLOAD`` — uploaded on the library's page.
    - ``SESSION_FILE`` — saved from one of the owner's session files.
    - ``MEETING`` — one of the owner's meetings, its minutes and transcript
      written out by the meeting pages and uploaded like ``UPLOAD``.
    """

    UPLOAD = "UPLOAD"
    SESSION_FILE = "SESSION_FILE"
    MEETING = "MEETING"


# Each library enforces its own live names. Only the platform also reserves keys.
ONE_LIVE_FILE_PER_NAME = "uq_library_file_user_id_filename_live"
ONE_LIVE_TEAM_FILE_PER_NAME = "uq_library_file_team_id_filename_live"
ONE_LIVE_PLATFORM_FILE_PER_NAME = "uq_library_file_platform_filename_live"
ONE_PLATFORM_FILE_PER_KEY = "uq_library_file_platform_file_key"


class LibraryFile(Base):
    __tablename__ = "library_file"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
    )
    is_platform_owned: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    platform_uploader_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="SET NULL"), nullable=True
    )
    # Only team uploads have a team.
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("team.id", ondelete="CASCADE"),
        nullable=True,
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_key: Mapped[str] = mapped_column(String, nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # What storage reported when the file was saved, never a client's claim: the
    # upload quota sums this column.
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    origin: Mapped[LibraryFileOrigin] = mapped_column(
        SAEnum(
            LibraryFileOrigin,
            name="library_file_origin",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    # The session a ``SESSION_FILE`` came from. Provenance, not a foreign
    # key, as ``project_file.origin_session_id`` is: it must survive the
    # session, and ``SET NULL`` would break
    # ``ck_library_file_origin_session_consistent``.
    origin_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # The meeting a ``MEETING`` file was written out from, by Meeting's own
    # id, as the meeting tables keep it: what tells the meeting pages a
    # meeting is in the library. Provenance, like ``origin_session_id``.
    # Null on the meeting files saved before it was kept.
    origin_meeting_id: Mapped[str | None] = mapped_column(String(520), nullable=True)
    # The file's type bucket, classified from its mime type and name in
    # SQL (``file_kind_case``), as the session files' list does: loaded
    # with every row, and what the list's ``kind`` filter compares.
    kind: Mapped[str] = column_property(file_kind_case(mime_type, filename))
    # Whether the file is an e-Glossary export read into a glossary.
    is_glossary: Mapped[bool] = column_property(exists().where(Glossary.library_file_id == id))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    # When a manager made the platform file visible to signed-in users.
    published_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # Soft-delete tombstone. NULL = live.
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            ONE_LIVE_FILE_PER_NAME,
            "user_id",
            "filename",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND team_id IS NULL"),
        ),
        Index(
            ONE_LIVE_TEAM_FILE_PER_NAME,
            "team_id",
            "filename",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND team_id IS NOT NULL"),
        ),
        Index(
            ONE_LIVE_PLATFORM_FILE_PER_NAME,
            "filename",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND is_platform_owned"),
        ),
        Index(
            ONE_PLATFORM_FILE_PER_KEY,
            "file_key",
            unique=True,
            postgresql_where=text("is_platform_owned"),
        ),
        CheckConstraint(
            "(is_platform_owned AND user_id IS NULL AND team_id IS NULL AND origin = 'UPLOAD') "
            "OR (NOT is_platform_owned AND user_id IS NOT NULL AND platform_uploader_id IS NULL "
            "AND published_at IS NULL)",
            name="ck_library_file_ownership",
        ),
        CheckConstraint(
            "team_id IS NULL OR published_at IS NULL",
            name="ck_library_file_team_unpublished",
        ),
        CheckConstraint(
            "(origin = 'SESSION_FILE') = (origin_session_id IS NOT NULL)",
            name="ck_library_file_origin_session_consistent",
        ),
        CheckConstraint(
            "origin_meeting_id IS NULL OR origin = 'MEETING'",
            name="ck_library_file_origin_meeting",
        ),
        # The list, newest first; leading with ``user_id``, it also serves
        # the quota's read by owner and the reference check that deleting a
        # ``user`` row runs.
        Index("ix_library_file_user_id_created_at", "user_id", text("created_at DESC")),
        # Which of a page of meetings the owner's library holds.
        Index(
            "ix_library_file_user_id_origin_meeting_id",
            "user_id",
            "origin_meeting_id",
            postgresql_where=text("origin_meeting_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        # A team's library, newest first.
        Index(
            "ix_library_file_team_id_created_at",
            "team_id",
            text("created_at DESC"),
            postgresql_where=text("team_id IS NOT NULL"),
        ),
        # ``assert_files_owned_by`` looks keys up with no owner filter.
        Index("ix_library_file_file_key", "file_key"),
        # The public library, newest first.
        Index(
            "ix_library_file_published_at",
            text("published_at DESC"),
            postgresql_where=text("published_at IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    def __repr__(self) -> str:
        return f"<LibraryFile(id={self.id}, user_id={self.user_id}, filename={self.filename!r})>"
