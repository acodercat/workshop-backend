"""A project's files: adding one, removing one, and reading the current
version of each.

:func:`add` and :func:`remove` are called on a project row the endpoint
has locked ``FOR UPDATE`` (see ``app/models/project.py``). That lock is
what makes the version allocation and the per-project cap exact rather
than race-acceptable: two adds to one project queue on it. Reads take no
lock. Nothing here commits; the caller owns the transaction.

Ownership is checked against whoever adds the file, with the predicates a
message attachment uses (a library file: one they may open); the
stored size is what storage reports, never the client's claim, because the
upload quota sums it; and the upload is retained (``file_storage.retain``)
last, after every refusal.
"""

import uuid

from sqlalchemy import Select, distinct, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.common.filenames import numbered_name
from app.errors import (
    ProjectFileLimitError,
    ProjectFileNameConflictError,
    ProjectFileNotFoundError,
)
from app.models.project import Project
from app.models.project_file import ProjectFile, ProjectFileOrigin
from app.schemas.project import ProjectFileSource
from app.services import file_storage
from app.services.library import files as library_files
from app.services.session.files import resolve_source

# Per-project cap on live file *names*. A new version of a name the project
# has is never refused: replacing a file must not need a delete first. Also
# what lets the client read a project's files in one request.
_MAX_FILES_PER_PROJECT = 100


def latest(project_id: uuid.UUID) -> Select[tuple[ProjectFile]]:
    """Each live name's highest version, newest first.

    A query rather than rows, so the endpoint can page it and count it with
    one definition of "the project's files".
    """
    current = (
        select(ProjectFile)
        .where(ProjectFile.project_id == project_id, ProjectFile.deleted_at.is_(None))
        .distinct(ProjectFile.filename)
        .order_by(ProjectFile.filename, ProjectFile.version.desc())
        .subquery()
    )
    row = aliased(ProjectFile, current)
    return select(row).order_by(row.created_at.desc(), row.id.desc())


async def get(db: AsyncSession, project_id: uuid.UUID, file_id: int) -> ProjectFile:
    """A live version of a file in this project.

    Any live version, not only the current one, so a list the client
    loaded before a newer version arrived still downloads what it shows.
    """
    file = await db.scalar(
        select(ProjectFile).where(
            ProjectFile.id == file_id,
            ProjectFile.project_id == project_id,
            ProjectFile.deleted_at.is_(None),
        )
    )
    if file is None:
        raise ProjectFileNotFoundError("Project file not found.")
    return file


async def add(
    db: AsyncSession, project: Project, body: ProjectFileSource, *, user_id: int
) -> tuple[ProjectFile, bool]:
    """Add a file to the project for ``user_id`` and say whether it was added.
    A taken name requires an explicit choice: a numbered name for the new
    file or a new version of the row the caller saw; a choice made about a
    name freed since is moot, and the file is added under it. The source is checked
    against them, and the file counts against their upload quota.

    The same file again — the current version of its name already holds
    its object — is not a new version: that version is returned, unadded.

    Raises the refusals of whichever source it came from —
    :class:`~app.errors.FileNotOwnedError` for an upload someone else
    holds, :class:`~app.errors.SessionNotFoundError` /
    :class:`~app.errors.FileNotInSessionError` for a session file,
    :class:`~app.errors.LibraryFileNotFoundError` for a library file they
    may not open — then :class:`~app.errors.ProjectFileLimitError`, and the
    storage errors of :func:`file_storage.confirmed_sizes` and
    :func:`file_storage.retain`.
    """
    file = ProjectFile(project_id=project.id, user_id=user_id)
    if body.library_file is not None:
        # A reference the project keeps: a public file added here stays
        # readable to the project's members after its publisher unpublishes
        # it, as a session that attached it keeps it. Intended — the
        # project took it in while it was offered to everyone.
        library_file = await library_files.get_readable(db, user_id, body.library_file.id)
        file.origin = ProjectFileOrigin.LIBRARY
        file.origin_library_file_id = library_file.id
        file.file_key = library_file.file_key
        file.filename = library_file.filename
        file.mime_type = library_file.mime_type
    else:
        source = await resolve_source(db, body, user_id=user_id)
        file.origin = (
            ProjectFileOrigin.UPLOAD
            if source.origin_session_id is None
            else ProjectFileOrigin.SESSION_FILE
        )
        file.origin_session_id = source.origin_session_id
        file.file_key = source.file_key
        file.filename = source.filename
        file.mime_type = source.mime_type
    current = await _current(db, project.id, file.filename)
    if current is not None and current.file_key == file.file_key:
        return current, False
    # A name freed meanwhile takes the file as it is, whatever was chosen:
    # nothing is left to replace or to keep beside.
    if current is not None and (body.keep_both or body.replace_file_id != current.id):
        suggested = await _numbered_filename(db, project.id, file.filename)
        if not body.keep_both:
            raise ProjectFileNameConflictError(file.filename, current.id, suggested)
        file.filename = suggested
    await _assert_headroom(db, project.id, file.filename)
    (file.size_bytes,) = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [file.file_key]
    )
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, [file.file_key])

    file.version = await _next_version(db, project.id, file.filename)
    db.add(file)
    project.updated_at = func.now()
    await db.flush()
    return file, True


async def remove(db: AsyncSession, project: Project, file: ProjectFile) -> None:
    """Soft-delete every version of the file's name.

    The owner removed the file, not its latest revision: deleting only that
    one would surface the version before it. A file of the same name added
    later numbers on from the highest version ever written.
    """
    await db.execute(
        update(ProjectFile)
        .where(
            ProjectFile.project_id == project.id,
            ProjectFile.filename == file.filename,
            ProjectFile.deleted_at.is_(None),
        )
        .values(deleted_at=func.now())
    )
    project.updated_at = func.now()


async def _current(db: AsyncSession, project_id: uuid.UUID, filename: str) -> ProjectFile | None:
    """The live version of this name the project shows, if it has one."""
    return await db.scalar(
        select(ProjectFile)
        .where(
            ProjectFile.project_id == project_id,
            ProjectFile.filename == filename,
            ProjectFile.deleted_at.is_(None),
        )
        .order_by(ProjectFile.version.desc())
        .limit(1)
    )


async def _numbered_filename(db: AsyncSession, project_id: uuid.UUID, filename: str) -> str:
    """First free numbered name under the same project lock as the write."""
    taken = await db.scalars(
        select(ProjectFile.filename)
        .where(ProjectFile.project_id == project_id, ProjectFile.deleted_at.is_(None))
        .distinct()
    )
    return numbered_name(filename, set(taken), start=1)


async def _assert_headroom(db: AsyncSession, project_id: uuid.UUID, filename: str) -> None:
    """Refuse a new name in a project already at the cap; never a new
    version of a name it has."""
    live = (ProjectFile.project_id == project_id) & ProjectFile.deleted_at.is_(None)
    if await db.scalar(select(exists().where(live, ProjectFile.filename == filename))):
        return
    names = await db.scalar(select(func.count(distinct(ProjectFile.filename))).where(live))
    if names is not None and names >= _MAX_FILES_PER_PROJECT:
        raise ProjectFileLimitError(_MAX_FILES_PER_PROJECT)


async def _next_version(db: AsyncSession, project_id: uuid.UUID, filename: str) -> int:
    """The version a new row of this name takes: one past the highest ever
    written, deleted ones included, so the unique constraint never collides.

    The allocation rule ``app/models/project_file.py`` states; correct
    only under the project's row lock.
    """
    highest = await db.scalar(
        select(func.max(ProjectFile.version)).where(
            ProjectFile.project_id == project_id,
            ProjectFile.filename == filename,
        )
    )
    return (highest or 0) + 1
