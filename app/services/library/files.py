"""A user's library files: listing them, saving one, and renaming one.

The library holds one live file per name
(``uq_library_file_user_id_filename_live``), and that index is the only
judge of it: :func:`add` replaces the file a name already has, and both it
and :func:`rename` turn the index's refusal into
:class:`~app.errors.LibraryFileNameConflictError` rather than reading
before they write. Nothing here commits; the caller owns the transaction.

Ownership is checked with the predicates a message attachment and a project
file use; the stored size is what OSS reports, never the client's claim,
because the upload quota sums it; and the object is taken off the
orphan-reaping rule *before* the commit, failing the save if storage
refuses — a library file may not be read for weeks, and one still tagged
would be deleted under the library in about a day. That step runs last,
after every refusal, because a refusal after it could not take the tag
back.
"""

from sqlalchemy import Select, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.filenames import filename_from_key
from app.common.search import ilike_contains
from app.errors import LibraryFileNameConflictError, LibraryFileNotFoundError
from app.models.library_file import LibraryFile, LibraryFileOrigin
from app.schemas.library import LibraryFileCreate
from app.services import file_storage
from app.services.session.files import assert_files_owned_by, owned_session_file

# The index that holds the library to one live file per name
# (``app/models/library_file.py``).
_ONE_LIVE_FILE_PER_NAME = "uq_library_file_user_id_filename_live"


def live(user_id: int, *, search: str | None = None) -> Select[tuple[LibraryFile]]:
    """The user's live files — those whose name contains ``search``, when it
    is given — newest first.

    A query rather than rows, so the endpoint can page it and count it with
    one definition of "the library's files".
    """
    files = select(LibraryFile).where(
        LibraryFile.user_id == user_id, LibraryFile.deleted_at.is_(None)
    )
    if search:
        files = files.where(ilike_contains(LibraryFile.filename, search))
    return files.order_by(LibraryFile.created_at.desc(), LibraryFile.id.desc())


async def get(db: AsyncSession, user_id: int, file_id: int) -> LibraryFile:
    """A live file in the user's library, or
    :class:`~app.errors.LibraryFileNotFoundError`."""
    file = await db.scalar(
        select(LibraryFile).where(
            LibraryFile.id == file_id,
            LibraryFile.user_id == user_id,
            LibraryFile.deleted_at.is_(None),
        )
    )
    if file is None:
        raise LibraryFileNotFoundError("Library file not found.")
    return file


async def add(db: AsyncSession, user_id: int, body: LibraryFileCreate) -> LibraryFile:
    """Save a file to the user's library, in place of any it has by that
    name.

    Raises the refusals of whichever source it came from —
    :class:`~app.errors.FileNotOwnedError` for an upload someone else
    holds, :class:`~app.errors.SessionNotFoundError` /
    :class:`~app.errors.FileNotInSessionError` for a session file — then
    the storage errors of :func:`file_storage.confirmed_sizes`,
    :class:`~app.errors.LibraryFileNameConflictError` when another save of
    the name landed first, and the storage error of
    :func:`file_storage.clear_orphan_tags`.
    """
    file = await _from_source(db, body, user_id=user_id)
    (file.size_bytes,) = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [file.file_key]
    )
    await db.execute(
        update(LibraryFile)
        .where(
            LibraryFile.user_id == user_id,
            LibraryFile.filename == file.filename,
            LibraryFile.deleted_at.is_(None),
        )
        .values(deleted_at=func.now())
    )
    file.user_id = user_id
    db.add(file)
    await _flush_name(db, file.filename)
    await file_storage.clear_orphan_tags(file_storage.SESSION_FILE_POLICY, [file.file_key])
    return file


async def rename(db: AsyncSession, file: LibraryFile, filename: str) -> None:
    """Give the file another name, or raise
    :class:`~app.errors.LibraryFileNameConflictError` if the library has a
    file of that name: a rename never replaces one."""
    file.filename = filename
    await _flush_name(db, filename)


async def _from_source(db: AsyncSession, body: LibraryFileCreate, *, user_id: int) -> LibraryFile:
    """The new row's identity and origin, from whichever source the body
    names, with that source's ownership checked."""
    if body.upload is not None:
        upload = body.upload
        # A key nobody holds passes: it is a fresh upload, knowable only by
        # whoever minted it.
        await assert_files_owned_by(db, user_id=user_id, file_keys=[upload.file_key])
        return LibraryFile(
            file_key=upload.file_key,
            filename=upload.filename,
            mime_type=upload.mime_type,
            origin=LibraryFileOrigin.UPLOAD,
        )
    assert body.session_file is not None  # LibraryFileCreate admits exactly one source
    bound = await owned_session_file(
        db,
        user_id=user_id,
        session_id=body.session_file.session_id,
        file_key=body.session_file.file_key,
    )
    return LibraryFile(
        file_key=bound.file_key,
        filename=bound.filename or filename_from_key(bound.file_key),
        mime_type=bound.mime_type,
        origin=LibraryFileOrigin.SESSION_FILE,
        origin_session_id=bound.session_id,
    )


async def _flush_name(db: AsyncSession, filename: str) -> None:
    """Write the pending row, reading the one-live-file-per-name index's
    refusal as the conflict it is — and no other constraint's. The
    transaction is spent after a refusal; the caller's request ends with
    it."""
    try:
        await db.flush()
    except IntegrityError as exc:
        diagnostics = getattr(exc.orig, "diag", None)
        if getattr(diagnostics, "constraint_name", None) != _ONE_LIVE_FILE_PER_NAME:
            raise
        raise LibraryFileNameConflictError(
            f"The library already has a file named {filename!r}."
        ) from exc
