"""A user's library files: listing them, saving one, renaming one, and
sharing one with everyone (the public library).

The library holds one live file per name
(``uq_library_file_user_id_filename_live``). :func:`add` replaces the file
a name already has only when the user said it may, and never a published
one; it and :func:`rename` turn the index's refusal — a save of the name
that landed first — into :class:`~app.errors.LibraryFileNameConflictError`.
A published file is taken back before it is deleted or replaced. Nothing
here commits; the caller owns the transaction.

Ownership is checked with the predicates a message attachment and a project
file use; the stored size is what OSS reports, never the client's claim,
because the upload quota sums it; and the object is taken off the
orphan-reaping rule *before* the commit, failing the save if storage
refuses — a library file may not be read for weeks, and one still tagged
would be deleted under the library in about a day. That step runs last,
after every refusal, because a refusal after it could not take the tag
back.
"""

from collections.abc import Collection
from pathlib import PurePosixPath

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.filenames import fit_filename, numbered_name
from app.common.search import ilike_contains
from app.database import violated_constraint
from app.errors import (
    LibraryFileNameConflictError,
    LibraryFileNotFoundError,
    LibraryFilePublishedError,
)
from app.models.library_file import ONE_LIVE_FILE_PER_NAME, LibraryFile, LibraryFileOrigin
from app.models.user import User
from app.schemas.library import LibraryFileCreate
from app.schemas.meeting import to_remote_id
from app.services import file_storage
from app.services.library import glossary
from app.services.session.files import resolve_source


def private(
    user_id: int,
    *,
    search: str | None = None,
    origin: LibraryFileOrigin | None = None,
    kind: str | None = None,
) -> Select[tuple[LibraryFile]]:
    """The user's live files they have not published, newest first —
    narrowed, when they are given, to the names that contain ``search``,
    to one ``origin`` and to one ``kind`` (``app/common/file_kind.py``).

    A query rather than rows, so the endpoint can page it and count it with
    one definition of "the library's files".
    """
    files = select(LibraryFile).where(*_unpublished(user_id), *_matching(search, kind))
    if origin is not None:
        files = files.where(LibraryFile.origin == origin)
    return files.order_by(LibraryFile.created_at.desc(), LibraryFile.id.desc())


def public(
    *, search: str | None = None, kind: str | None = None
) -> Select[tuple[LibraryFile, str]]:
    """Everyone's published files with the name of who published each,
    most recently published first, narrowed as :func:`private` narrows."""
    return (
        select(LibraryFile, User.name)
        .join(User, User.id == LibraryFile.user_id)
        .where(
            LibraryFile.published_at.is_not(None),
            LibraryFile.deleted_at.is_(None),
            *_matching(search, kind),
        )
        .order_by(LibraryFile.published_at.desc(), LibraryFile.id.desc())
    )


def _unpublished(user_id: int) -> list[ColumnElement[bool]]:
    """The user's live files they have not published."""
    return [
        LibraryFile.user_id == user_id,
        LibraryFile.deleted_at.is_(None),
        LibraryFile.published_at.is_(None),
    ]


def _matching(search: str | None, kind: str | None) -> list[ColumnElement[bool]]:
    """The files whose name contains ``search``, of one ``kind``; neither
    narrows anything when it is not given."""
    conditions = []
    if search:
        conditions.append(ilike_contains(LibraryFile.filename, search))
    if kind is not None:
        conditions.append(LibraryFile.kind == kind)
    return conditions


async def counts(db: AsyncSession, user_id: int) -> dict[LibraryFileOrigin, int]:
    """How many of :func:`private`'s files the user has from each origin;
    an origin they have none from is absent."""
    rows = await db.execute(
        select(LibraryFile.origin, func.count())
        .where(*_unpublished(user_id))
        .group_by(LibraryFile.origin)
    )
    return {origin: count for origin, count in rows.tuples()}


async def saved_meetings(db: AsyncSession, user_id: int, remote_ids: Collection[str]) -> set[str]:
    """Which of ``remote_ids`` — meetings by Meeting's own id — the user's
    library holds a live file of."""
    if not remote_ids:
        return set()
    held = await db.scalars(
        select(LibraryFile.origin_meeting_id).where(
            LibraryFile.user_id == user_id,
            LibraryFile.origin_meeting_id.in_(remote_ids),
            LibraryFile.deleted_at.is_(None),
        )
    )
    return {remote_id for remote_id in held if remote_id is not None}


async def get(db: AsyncSession, user_id: int, file_id: int) -> LibraryFile:
    """A live file in the user's library, public or not — one they may
    change — or :class:`~app.errors.LibraryFileNotFoundError`."""
    return await _one(db, file_id, LibraryFile.user_id == user_id)


async def get_readable(db: AsyncSession, user_id: int, file_id: int) -> LibraryFile:
    """A live file the user may open: their own, or a published one."""
    return await _one(
        db,
        file_id,
        (LibraryFile.user_id == user_id) | LibraryFile.published_at.is_not(None),
    )


async def _one(db: AsyncSession, file_id: int, visible: ColumnElement[bool]) -> LibraryFile:
    file = await db.scalar(
        select(LibraryFile).where(
            LibraryFile.id == file_id, LibraryFile.deleted_at.is_(None), visible
        )
    )
    if file is None:
        raise LibraryFileNotFoundError("Library file not found.")
    return file


def set_published(file: LibraryFile, published: bool) -> None:
    """Share the file with everyone, or take it back. Publishing a file
    already public keeps when it was first published."""
    if not published:
        file.published_at = None
    elif file.published_at is None:
        file.published_at = func.now()


async def add(db: AsyncSession, user_id: int, body: LibraryFileCreate) -> LibraryFile:
    """Save a file to the user's library — in place of the one it has by
    that name when ``body.replace`` says so, or beside it, numbered, when
    ``body.keep_both`` does.

    An e-Glossary export becomes a glossary as it is saved
    (:func:`app.services.library.glossary.read`), read before the name is
    taken so the row lock is not held across the download.

    Raises the refusals of whichever source it came from —
    :class:`~app.errors.FileNotOwnedError` for an upload someone else
    holds, :class:`~app.errors.SessionNotFoundError` /
    :class:`~app.errors.FileNotInSessionError` for a session file — then
    the storage errors of :func:`file_storage.confirmed_sizes`,
    :class:`~app.errors.LibraryFileNameConflictError` for a name the
    library has (see :func:`_take_name`),
    :class:`~app.errors.LibraryFilePublishedError` for one a published
    file has, :class:`~app.errors.GlossaryInvalidError` for
    an export that cannot be read, and the storage error of
    :func:`file_storage.clear_orphan_tags`.
    """
    source = await resolve_source(db, body, user_id=user_id)
    file = LibraryFile(
        user_id=user_id,
        file_key=source.file_key,
        filename=source.filename,
        mime_type=source.mime_type,
        origin=_origin(body),
        origin_session_id=source.origin_session_id,
        origin_meeting_id=None if body.meeting_id is None else to_remote_id(body.meeting_id),
    )
    (file.size_bytes,) = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [file.file_key]
    )
    parsed = await glossary.read(file)
    if body.keep_both:
        file.filename = await _name_beside(db, user_id, file.filename)
    replaced = await _take_name(db, user_id, file.filename, replace=body.replace)
    db.add(file)
    await _flush_name(db, file.filename)
    if parsed is not None:
        await glossary.store(db, file, parsed)
    if replaced:
        if parsed is not None:
            await glossary.move_defaults(db, replaced.id, file)
        await glossary.forget(db, [replaced.id])
    await file_storage.clear_orphan_tags(file_storage.SESSION_FILE_POLICY, [file.file_key])
    return file


async def _name_beside(db: AsyncSession, user_id: int, filename: str) -> str:
    """The name a file kept beside the user's file of ``filename`` takes
    (:func:`numbered_name`). Two saves at once may pick the same one; the
    later is refused as a conflict (:func:`_flush_name`)."""
    stem = filename.removesuffix(PurePosixPath(filename).suffix)
    taken = set(
        await db.scalars(
            select(LibraryFile.filename).where(
                LibraryFile.user_id == user_id,
                LibraryFile.filename.startswith(stem, autoescape=True),
                LibraryFile.deleted_at.is_(None),
            )
        )
    )
    return numbered_name(filename, taken)


async def _take_name(
    db: AsyncSession, user_id: int, filename: str, *, replace: bool
) -> LibraryFile | None:
    """Free ``filename`` for a new file: the file that has it, deleted when
    ``replace`` allows, or :class:`~app.errors.LibraryFileNameConflictError`
    when it does not. A published one is refused either way — the user does
    not see it among their files. Of two replacements at once, the later
    meets the one-name index and is refused as a conflict
    (:func:`_flush_name`)."""
    held = await db.scalar(
        select(LibraryFile).where(
            LibraryFile.user_id == user_id,
            LibraryFile.filename == filename,
            LibraryFile.deleted_at.is_(None),
        )
    )
    if held is None:
        return None
    if held.published_at is not None:
        raise LibraryFilePublishedError(f"{filename!r} is in the public library.")
    if not replace:
        raise LibraryFileNameConflictError(f"The library already has a file named {filename!r}.")
    held.deleted_at = func.now()
    # Gone before the new file is written, for the one-name index.
    await db.flush()
    return held


async def remove(db: AsyncSession, file: LibraryFile) -> None:
    """Take the file out of the library, and with it the glossary it is —
    or :class:`~app.errors.LibraryFilePublishedError` while it is public.
    The OSS object stays: a session or a project may bind the same key."""
    if file.published_at is not None:
        raise LibraryFilePublishedError(f"File {file.id} is in the public library.")
    file.deleted_at = func.now()
    await glossary.forget(db, [file.id])


def _origin(body: LibraryFileCreate) -> LibraryFileOrigin:
    """Where the file ``body`` saves came from."""
    if body.session_file is not None:
        return LibraryFileOrigin.SESSION_FILE
    return LibraryFileOrigin.MEETING if body.meeting_id is not None else LibraryFileOrigin.UPLOAD


async def rename(db: AsyncSession, file: LibraryFile, filename: str) -> None:
    """Give the file another name, or raise
    :class:`~app.errors.LibraryFileNameConflictError` if the library has a
    file of that name: a rename never replaces one. A name given without an
    extension keeps the file's: dropping it would leave a file nothing can
    open."""
    if not PurePosixPath(filename).suffix:
        filename = fit_filename(filename + PurePosixPath(file.filename).suffix)
    file.filename = filename
    await _flush_name(db, filename)


async def _flush_name(db: AsyncSession, filename: str) -> None:
    """Write the pending row, reading the one-live-file-per-name index's
    refusal as the conflict it is — and no other constraint's. The
    transaction is spent after a refusal; the caller's request ends with
    it."""
    try:
        await db.flush()
    except IntegrityError as exc:
        if violated_constraint(exc) != ONE_LIVE_FILE_PER_NAME:
            raise
        raise LibraryFileNameConflictError(
            f"The library already has a file named {filename!r}."
        ) from exc
