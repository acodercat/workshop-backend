"""Who may use an uploaded ``file_key``, and how much a user may upload.

Four questions, all answered from the tables that record a binding:
whether a key is bound to a given session (the download and preview
endpoints ask), which file a :class:`~app.schemas.file.FileSource` names
(adding one to a project or to the library asks), whether anyone other
than the caller holds a key they are about to store (every write path
asks — a message attachment, a project file and a library file alike),
and whether one more upload fits the user's quota (minting an upload URL
asks).

Pure DB queries — no FastAPI / HTTP concerns. Each refusal is a typed
application error the shared handler renders, so the module works the same
from a worker or a test with no HTTP envelope.
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import case, exists, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.filenames import filename_from_key, fit_filename
from app.errors import (
    FileCountQuotaExceededError,
    FileNotInSessionError,
    FileNotOwnedError,
    FileSizeQuotaExceededError,
    LibraryFileNotFoundError,
    SessionNotFoundError,
)
from app.models.library_file import LibraryFile
from app.models.project import Project
from app.models.project_file import ProjectFile
from app.models.session import Session
from app.models.session_files import SessionFile, SessionFileOrigin
from app.schemas.file import FileRef, FileSource
from app.services.team.access import team_ids_of
from config import settings


async def assert_file_belongs_to_session(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    file_key: str,
) -> None:
    """Raise :class:`FileNotInSessionError` if ``file_key`` is not
    bound to ``session_id``.

    Single indexed lookup: ``uq_session_files_session_id_file_key`` leads
    with ``session_id`` and covers both columns."""
    stmt = (
        select(SessionFile.id)
        .where(SessionFile.session_id == session_id)
        .where(SessionFile.file_key == file_key)
        .limit(1)
    )
    if (await db.execute(stmt)).first() is None:
        raise FileNotInSessionError(f"file_key {file_key!r} is not bound to session {session_id}")


async def owned_session_file(
    db: AsyncSession,
    *,
    user_id: int,
    session_id: uuid.UUID,
    file_key: str,
) -> SessionFile:
    """The binding of ``file_key`` to one of the caller's live sessions.

    Two refusals, in the order the download endpoint gives them: a session
    the caller cannot see is a 404, and a key not bound to it a 403 — so a
    probe cannot use somebody else's key against a session it owns.
    """
    session_is_theirs = await db.scalar(
        select(
            exists().where(
                Session.id == session_id,
                Session.user_id == user_id,
                Session.deleted_at.is_(None),
            )
        )
    )
    if not session_is_theirs:
        raise SessionNotFoundError("Session not found.")
    bound = await db.scalar(
        select(SessionFile)
        .where(SessionFile.session_id == session_id, SessionFile.file_key == file_key)
        .limit(1)
    )
    if bound is None:
        raise FileNotInSessionError(f"file_key {file_key!r} is not bound to session {session_id}")
    return bound


@dataclass(frozen=True)
class SourcedFile:
    """The file a :class:`~app.schemas.file.FileSource` names, ready to be
    kept: ``origin_session_id`` is the session it came from, ``None`` for an
    upload."""

    file_key: str
    filename: str
    mime_type: str | None
    origin_session_id: uuid.UUID | None


async def resolve_source(db: AsyncSession, source: FileSource, *, user_id: int) -> SourcedFile:
    """The file ``source`` names, with its ownership checked.

    A session file keeps the name it was bound under — read from its key
    when it has none, and shortened when longer than a kept file's column.
    """
    if source.upload is not None:
        upload = source.upload
        # A key nobody holds passes: it is a fresh upload, knowable only by
        # whoever minted it.
        await assert_team_file_refs(db, user_id, [upload])
        await assert_files_owned_by(db, user_id=user_id, file_keys=[upload.file_key])
        return SourcedFile(
            file_key=upload.file_key,
            filename=upload.filename,
            mime_type=upload.mime_type,
            origin_session_id=None,
        )
    assert source.session_file is not None  # FileSource admits exactly one source
    bound = await owned_session_file(
        db,
        user_id=user_id,
        session_id=source.session_file.session_id,
        file_key=source.session_file.file_key,
    )
    await assert_files_owned_by(db, user_id=user_id, file_keys=[bound.file_key])
    return SourcedFile(
        file_key=bound.file_key,
        filename=fit_filename(bound.filename or filename_from_key(bound.file_key)),
        mime_type=bound.mime_type,
        origin_session_id=bound.session_id,
    )


async def assert_team_file_refs(db: AsyncSession, user_id: int, files: list[FileRef]) -> None:
    """A stale selection must fail even when another source still holds the bytes."""
    requested = {(f.team_file_id, f.file_key) for f in files if f.team_file_id is not None}
    if not requested:
        return
    rows = await db.execute(
        select(LibraryFile.id, LibraryFile.file_key).where(
            LibraryFile.id.in_([file_id for file_id, _ in requested]),
            LibraryFile.team_id.in_(team_ids_of(user_id)),
            LibraryFile.deleted_at.is_(None),
        )
    )
    if requested != set(rows.tuples().all()):
        raise LibraryFileNotFoundError("The selected team file is no longer available.")


async def assert_files_owned_by(
    db: AsyncSession,
    *,
    user_id: int,
    file_keys: Collection[str],
) -> None:
    """Raise :class:`FileNotOwnedError` for keys held only by others
    and not shared with the caller through the platform or a team.

    The one definition of "may this caller reference this upload", read by
    every path that stores a ``file_key`` on the caller's behalf — a message
    attachment, a project file and a library file alike. It is load-bearing: a share
    viewer legitimately holds the ``file_key`` of a file in the session
    shared with them, and a path that let them store it would let them keep
    minting download URLs after the share was revoked.

    "Held" means any of the three tables. A file uploaded on a project's
    page or the library's is in ``project_file`` or ``library_file`` alone;
    a check that read only ``session_files`` would treat it as unbound
    indefinitely, and the first stranger to learn the key could bind it and
    lock its real owner out of their own file. Deleted project and library
    files still count: the object is still their owner's, as a soft-deleted
    session's uploads are.

    A key nobody holds passes. It is only knowable by whoever minted the
    presigned upload, and refusing it would refuse every fresh upload.

    A shared team upload belongs to the team. Its uploader and those who
    attached it can still read their own message history, but this does not
    give them a fresh reference after loss of access. An independent original
    in a project, personal library or earlier session remains usable.

    ``IS DISTINCT FROM`` rather than ``!=`` for rows whose owner is NULL:
    ``user_id != 7`` is unknown for such a row and drops it, so the caller
    would pass on a key someone else's row holds; ``IS DISTINCT FROM 7``
    keeps it, and the check fails closed.
    """
    if not file_keys:
        return
    # A session binding that predates the team copy can be the original.
    # A later binding is history only. The same rule covers legacy messages
    # that never stored the library row id.
    from_team = exists().where(
        LibraryFile.file_key == SessionFile.file_key,
        LibraryFile.team_id.is_not(None),
        LibraryFile.created_at <= SessionFile.created_at,
        LibraryFile.origin_session_id.is_distinct_from(SessionFile.session_id),
    )
    holders = union_all(
        select(SessionFile.file_key, SessionFile.user_id).where(
            SessionFile.file_key.in_(file_keys), ~from_team
        ),
        select(ProjectFile.file_key, ProjectFile.user_id).where(
            ProjectFile.file_key.in_(file_keys)
        ),
        select(
            LibraryFile.file_key, case((LibraryFile.team_id.is_(None), LibraryFile.user_id))
        ).where(LibraryFile.file_key.in_(file_keys)),
    ).cte("holders")
    held_by_caller = select(holders.c.file_key).where(holders.c.user_id == user_id)
    shared = select(LibraryFile.file_key).where(
        LibraryFile.file_key.in_(file_keys),
        LibraryFile.published_at.is_not(None) | LibraryFile.team_id.in_(team_ids_of(user_id)),
        LibraryFile.deleted_at.is_(None),
    )
    foreign_key = (
        select(holders.c.file_key)
        .where(
            holders.c.user_id.is_distinct_from(user_id),
            holders.c.file_key.not_in(held_by_caller),
            holders.c.file_key.not_in(shared),
        )
        .limit(1)
    )
    foreign = (await db.execute(foreign_key)).scalar_one_or_none()
    if foreign is not None:
        raise FileNotOwnedError(f"file_key {foreign!r} belongs to another user")


async def assert_upload_quota(
    db: AsyncSession,
    *,
    user_id: int,
    incoming_size_bytes: int,
) -> None:
    """Raise :class:`FileSizeQuotaExceededError` or
    :class:`FileCountQuotaExceededError` if this upload would put the user
    over a per-user quota. Two gates, both over the objects counted below, each
    once:

    - **Total size** (primary): summed ``size_bytes`` plus this upload
      must stay under ``max_session_files_bytes_per_user``. This gate
      tracks real storage cost.
    - **Count** (backstop): guards against many-tiny-files row explosion
      that the size gate alone wouldn't catch.

    Only ``UPLOAD`` rows count — files the user uploaded directly.
    ``DELIVERABLE`` (tool outputs) and ``INTERNAL`` (``read_image``
    inputs, office→PDF preview sidecars) are written by the worker with
    no upload-time gate, so counting them here would let heavy agent use
    silently exhaust a user's upload headroom.

    Counted per *object*, not per binding. One upload can be bound to many
    sessions while occupying storage exactly once, so charging it per binding
    would be billing for storage nobody is using. Every file the user added
    to a project is folded in from ``project_file`` — uploaded on its page,
    or added from a session, which it outlives. Those count while both the
    file and its project are live: deleting either frees the quota, as
    deleting a session does. Every file in the user's library, and every one
    they added to a team's, is folded in from ``library_file`` the same way,
    while it is live.

    ``size_bytes`` on every row is the size storage reported when the file was
    bound or attached (``file_storage.confirmed_sizes``), never a client's
    declaration; pre-backfill rows with a null size contribute 0 to the
    sum. Race-acceptable: two concurrent mints
    at the boundary can both pass, leaving the user slightly over — not
    worth a row lock for a soft policy limit.
    """
    bound = (
        select(SessionFile.file_key, SessionFile.size_bytes)
        .join(Session, Session.id == SessionFile.session_id)
        .where(
            Session.user_id == user_id,
            Session.deleted_at.is_(None),
            SessionFile.origin == SessionFileOrigin.UPLOAD,
        )
    )
    shared = (
        select(ProjectFile.file_key, ProjectFile.size_bytes)
        .join(Project, Project.id == ProjectFile.project_id)
        .where(
            ProjectFile.user_id == user_id,
            ProjectFile.deleted_at.is_(None),
            Project.deleted_at.is_(None),
        )
    )
    # ``max`` rather than ``any``: the same object is the same number of
    # bytes wherever it is bound, so this picks that number deterministically
    # instead of leaving it to the planner.
    kept = select(LibraryFile.file_key, LibraryFile.size_bytes).where(
        LibraryFile.user_id == user_id,
        LibraryFile.deleted_at.is_(None),
    )
    objects = bound.union_all(shared, kept).subquery()
    per_object = (
        select(
            objects.c.file_key,
            func.max(objects.c.size_bytes).label("size_bytes"),
        )
        .group_by(objects.c.file_key)
        .subquery()
    )
    count, used_bytes = (
        await db.execute(
            select(
                func.count(per_object.c.file_key),
                func.coalesce(func.sum(per_object.c.size_bytes), 0),
            )
        )
    ).one()

    size_cap = settings.max_session_files_bytes_per_user
    if used_bytes + incoming_size_bytes > size_cap:
        raise FileSizeQuotaExceededError(
            f"upload would put the user at "
            f"{(used_bytes + incoming_size_bytes) / 1024**3:.2f} GB of "
            f"uploaded files; per-user limit is {size_cap / 1024**3:.1f} GB"
        )
    if count >= settings.max_session_files_per_user:
        raise FileCountQuotaExceededError(
            f"user already has {count} uploaded files; "
            f"per-user limit is {settings.max_session_files_per_user}"
        )
