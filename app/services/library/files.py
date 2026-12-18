"""Personal, team and platform library files.

Each library holds one live file per name. Only personal and team saves
may replace a file. Platform uploads register once per key, and managers
must withdraw a publication before deleting it. Nothing here commits;
the caller owns the transaction.

Ownership is checked with the predicates a message attachment and a project
file use; the stored size is what storage reports, never the client's claim,
because the upload quota sums it; and the upload is retained
(``file_storage.retain``) last, after every refusal.
"""

import uuid
from collections.abc import Collection
from dataclasses import replace
from pathlib import PurePosixPath

from sqlalchemy import ColumnElement, Select, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.filenames import fit_filename, numbered_name, numbered_names_prefix
from app.common.search import ilike_contains
from app.database import violated_constraint
from app.errors import (
    FileNotOwnedError,
    LibraryFileNameConflictError,
    LibraryFileNotFoundError,
    LibraryFilePublishedError,
)
from app.models.library_file import (
    ONE_LIVE_FILE_PER_NAME,
    ONE_LIVE_PLATFORM_FILE_PER_NAME,
    ONE_LIVE_TEAM_FILE_PER_NAME,
    ONE_PLATFORM_FILE_PER_KEY,
    LibraryFile,
    LibraryFileOrigin,
)
from app.models.team import Team
from app.models.team_member import TeamMember
from app.models.user import User
from app.schemas.library import LibraryFileSave
from app.schemas.meeting import HostedMeetingId, to_remote_id
from app.services import file_storage
from app.services.library import glossary
from app.services.session.files import resolve_source
from app.services.team.access import require_file_editor, team_ids_of

# Only library managers can mint uploads in this namespace. The same document
# bucket lets the existing preview, glossary and attachment paths read them.
PLATFORM_POLICY = replace(file_storage.SESSION_FILE_POLICY, key_prefix="platform-library")


def private(
    user_id: int,
    *,
    search: str | None = None,
    origin: LibraryFileOrigin | None = None,
    kind: str | None = None,
) -> Select[tuple[LibraryFile]]:
    """The user's live private files, newest first —
    narrowed, when they are given, to the names that contain ``search``,
    to one ``origin`` and to one ``kind`` (``app/common/file_kind.py``).

    A query rather than rows, so the endpoint can page it and count it with
    one definition of "the library's files".
    """
    files = select(LibraryFile).where(_live_private(user_id), *_matching(search, kind))
    if origin is not None:
        files = files.where(LibraryFile.origin == origin)
    return files.order_by(LibraryFile.created_at.desc(), LibraryFile.id.desc())


def platform(*, search: str | None = None, kind: str | None = None) -> Select[tuple[LibraryFile]]:
    """All live platform files, including drafts. Managers only."""
    return select(LibraryFile).where(
        LibraryFile.is_platform_owned.is_(True),
        LibraryFile.deleted_at.is_(None),
        *_matching(search, kind),
    )


def public(*, search: str | None = None, kind: str | None = None) -> Select[tuple[LibraryFile]]:
    """Published platform files; removing an uploader never removes a publication."""
    return (
        platform(search=search, kind=kind)
        .where(LibraryFile.published_at.is_not(None))
        .order_by(LibraryFile.published_at.desc(), LibraryFile.id.desc())
    )


def of_teams(
    user_id: int,
    *,
    team_id: uuid.UUID | None = None,
    search: str | None = None,
    kind: str | None = None,
) -> Select[tuple[LibraryFile, str, str]]:
    """The live files of the teams the user is in — of one, given
    ``team_id`` — with who added each and the team's name, newest first,
    narrowed as :func:`private` narrows."""
    files = (
        select(LibraryFile, User.name, Team.name)
        .join(User, User.id == LibraryFile.user_id)
        .join(Team, Team.id == LibraryFile.team_id)
        .where(
            LibraryFile.team_id.in_(team_ids_of(user_id)),
            LibraryFile.deleted_at.is_(None),
            *_matching(search, kind),
        )
    )
    if team_id is not None:
        files = files.where(LibraryFile.team_id == team_id)
    return files.order_by(LibraryFile.created_at.desc(), LibraryFile.id.desc())


def _own(user_id: int) -> ColumnElement[bool]:
    """The files in the user's own library — not the ones they added to a
    team's."""
    return (LibraryFile.user_id == user_id) & LibraryFile.team_id.is_(None)


def _shelf(user_id: int, team_id: uuid.UUID | None) -> ColumnElement[bool]:
    """The files of the library a save goes to: a team's, or the user's
    own."""
    return _own(user_id) if team_id is None else LibraryFile.team_id == team_id


def _live_private(user_id: int) -> ColumnElement[bool]:
    return _own(user_id) & LibraryFile.deleted_at.is_(None)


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
        .where(_live_private(user_id))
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
    """A live file in the user's own library — one they may
    change — or :class:`~app.errors.LibraryFileNotFoundError`. A team file
    is changed through its team (:func:`get_of_team`)."""
    return await _one(db, file_id, _own(user_id))


async def get_of_team(db: AsyncSession, team_id: uuid.UUID, file_id: int) -> LibraryFile:
    """A live file in the team's library."""
    return await _one(db, file_id, LibraryFile.team_id == team_id)


async def get_readable(db: AsyncSession, user_id: int, file_id: int) -> LibraryFile:
    """A live file the user may open: their own, a published one, or one of
    a team they are in."""
    return await _one(
        db,
        file_id,
        _own(user_id)
        | (LibraryFile.is_platform_owned.is_(True) & LibraryFile.published_at.is_not(None))
        | LibraryFile.team_id.in_(team_ids_of(user_id)),
    )


async def get_platform(db: AsyncSession, file_id: int, *, for_update: bool = False) -> LibraryFile:
    """Managers edit the shared shelf, never a user's files. Serialize mutations
    so a concurrent publication can't race a draft deletion."""
    return await _one(db, file_id, LibraryFile.is_platform_owned.is_(True), for_update=for_update)


async def _one(
    db: AsyncSession, file_id: int, visible: ColumnElement[bool], *, for_update: bool = False
) -> LibraryFile:
    stmt = select(LibraryFile).where(
        LibraryFile.id == file_id, LibraryFile.deleted_at.is_(None), visible
    )
    file = await db.scalar(stmt.with_for_update() if for_update else stmt)
    if file is None:
        raise LibraryFileNotFoundError("Library file not found.")
    return file


def set_published(file: LibraryFile, published: bool) -> None:
    """Only platform files may move between draft and published."""
    if not file.is_platform_owned:
        raise LibraryFileNotFoundError("Platform file not found.")
    if not published:
        file.published_at = None
    elif file.published_at is None:
        file.published_at = func.now()


async def _registered_platform_file(db: AsyncSession, file_key: str) -> LibraryFile | None:
    """A retry returns the current file, never a new draft or a removed file."""
    file = await db.scalar(
        select(LibraryFile)
        .where(LibraryFile.is_platform_owned, LibraryFile.file_key == file_key)
        .with_for_update()
    )
    if file is not None and file.deleted_at is not None:
        raise LibraryFileNotFoundError("This platform upload was removed.")
    return file


async def add_platform(
    db: AsyncSession, uploader_id: int, *, file_key: str, filename: str
) -> LibraryFile:
    """Register a new platform upload as a draft, or return its existing row."""
    prefix, _, rest = file_key.partition("/")
    upload_id, _, key_name = rest.partition("/")
    try:
        canonical_id = str(uuid.UUID(upload_id, version=4))
    except ValueError as exc:
        raise FileNotOwnedError("Expected a platform upload.") from exc
    if prefix != PLATFORM_POLICY.key_prefix or upload_id != canonical_id or key_name != filename:
        raise FileNotOwnedError("Expected a platform upload.")

    existing = await _registered_platform_file(db, file_key)
    if existing is not None:
        return existing

    (size,) = await file_storage.confirmed_sizes(PLATFORM_POLICY, [file_key])
    file = LibraryFile(
        is_platform_owned=True,
        platform_uploader_id=uploader_id,
        origin=LibraryFileOrigin.UPLOAD,
        file_key=file_key,
        filename=filename,
        mime_type=PLATFORM_POLICY.allowed_types.get(
            PurePosixPath(filename).suffix.lower(), "application/octet-stream"
        ),
        size_bytes=size,
    )
    parsed = await glossary.read(file)
    # Concurrent registrations can collide on *either* unique index. Roll
    # back just the insert so we can read the winner before reporting a 409.
    try:
        async with db.begin_nested():
            db.add(file)
    except IntegrityError as exc:
        if violated_constraint(exc) not in (
            ONE_PLATFORM_FILE_PER_KEY,
            ONE_LIVE_PLATFORM_FILE_PER_NAME,
        ):
            raise
        existing = await _registered_platform_file(db, file_key)
        if existing is not None:
            return existing
        raise LibraryFileNameConflictError(
            f"The library already has a file named {filename!r}."
        ) from exc
    if parsed is not None:
        await glossary.store(db, file, parsed)
    await file_storage.retain(PLATFORM_POLICY, [file_key])
    return file


async def add(
    db: AsyncSession,
    user_id: int,
    body: LibraryFileSave,
    *,
    meeting_id: HostedMeetingId | None = None,
    member: TeamMember | None = None,
) -> LibraryFile:
    """Save a file to the user's library, or, given ``member`` (their place
    in a team), to that team's: in place of the one it has by that name when
    ``body.replace`` says so, or beside it, numbered, when ``body.keep_both``
    does. ``meeting_id`` marks an upload as that meeting written out.

    An e-Glossary export saved to the user's own library becomes a glossary
    as it is saved (:func:`app.services.library.glossary.read`), read before
    the name is taken so the row lock is not held across the download.

    Raises the refusals of whichever source it came from —
    :class:`~app.errors.FileNotOwnedError` for an upload someone else
    holds, :class:`~app.errors.SessionNotFoundError` /
    :class:`~app.errors.FileNotInSessionError` for a session file — then
    the storage errors of :func:`file_storage.confirmed_sizes`,
    :class:`~app.errors.LibraryFileNameConflictError` for a name the
    library has (see :func:`_take_name`),
    :class:`~app.errors.TeamPermissionError` for a team file the
    member may not replace, :class:`~app.errors.GlossaryInvalidError` for an export
    that cannot be read, and the storage errors of
    :func:`file_storage.retain`.
    """
    source = await resolve_source(db, body, user_id=user_id)
    file = LibraryFile(
        user_id=user_id,
        team_id=None if member is None else member.team_id,
        file_key=source.file_key,
        filename=source.filename,
        mime_type=source.mime_type,
        origin=_origin(source.origin_session_id, meeting_id),
        origin_session_id=source.origin_session_id,
        origin_meeting_id=None if meeting_id is None else to_remote_id(meeting_id),
    )
    (file.size_bytes,) = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [file.file_key]
    )
    # The same e-Glossary checks apply before any replacement. Only a
    # personal upload contributes terms to the user's translation tools.
    parsed = await glossary.read(file)
    if member is not None:
        parsed = None
    shelf = _shelf(user_id, file.team_id)
    if body.keep_both:
        file.filename = await _name_beside(db, shelf, file.filename)
    replaced = await _take_name(db, shelf, file.filename, replace=body.replace, member=member)
    db.add(file)
    await _flush_name(db, file.filename)
    if parsed is not None:
        await glossary.store(db, file, parsed)
    if replaced:
        if parsed is not None:
            await glossary.move_defaults(db, replaced.id, file)
        await glossary.forget(db, [replaced.id])
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, [file.file_key])
    return file


async def _name_beside(db: AsyncSession, shelf: ColumnElement[bool], filename: str) -> str:
    """The name a file kept beside the library's file of ``filename`` takes
    (:func:`numbered_name`). Two saves at once may pick the same one; the
    later is refused as a conflict (:func:`_flush_name`)."""
    taken = set(
        await db.scalars(
            select(LibraryFile.filename).where(
                shelf,
                LibraryFile.filename.startswith(numbered_names_prefix(filename), autoescape=True),
                LibraryFile.deleted_at.is_(None),
            )
        )
    )
    return numbered_name(filename, taken)


async def _take_name(
    db: AsyncSession,
    shelf: ColumnElement[bool],
    filename: str,
    *,
    replace: bool,
    member: TeamMember | None,
) -> LibraryFile | None:
    """Free ``filename`` for a new file: the file that has it, deleted when
    ``replace`` allows, or :class:`~app.errors.LibraryFileNameConflictError`
    when it does not. In a team the ``member`` must also be allowed to
    change the file. Of two replacements at once, the later meets the one-name index
    and is refused as a conflict (:func:`_flush_name`)."""
    held = await db.scalar(
        select(LibraryFile).where(
            shelf,
            LibraryFile.filename == filename,
            LibraryFile.deleted_at.is_(None),
        )
    )
    if held is None:
        return None
    if not replace:
        raise LibraryFileNameConflictError(f"The library already has a file named {filename!r}.")
    if member is not None:
        require_file_editor(member, held)
    held.deleted_at = func.now()
    # Gone before the new file is written, for the one-name index.
    await db.flush()
    return held


async def remove(db: AsyncSession, file: LibraryFile) -> None:
    """Take the file out of the library, and with it the glossary it is —
    or :class:`~app.errors.LibraryFilePublishedError` while it is public.
    The stored object stays: a session or a project may bind the same key."""
    if file.published_at is not None:
        raise LibraryFilePublishedError(f"File {file.id} is in the public library.")
    file.deleted_at = func.now()
    await glossary.forget(db, [file.id])


async def remove_of_team(db: AsyncSession, team_id: uuid.UUID) -> None:
    """Take every file out of a team's library — the team is being deleted.
    A team file is never published nor a glossary, so this is all there is
    to it."""
    await db.execute(
        update(LibraryFile)
        .where(LibraryFile.team_id == team_id, LibraryFile.deleted_at.is_(None))
        .values(deleted_at=func.now())
    )


def _origin(
    origin_session_id: uuid.UUID | None, meeting_id: HostedMeetingId | None
) -> LibraryFileOrigin:
    """Where a saved file came from."""
    if origin_session_id is not None:
        return LibraryFileOrigin.SESSION_FILE
    return LibraryFileOrigin.MEETING if meeting_id is not None else LibraryFileOrigin.UPLOAD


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
        if violated_constraint(exc) not in (
            ONE_LIVE_FILE_PER_NAME,
            ONE_LIVE_TEAM_FILE_PER_NAME,
            ONE_LIVE_PLATFORM_FILE_PER_NAME,
        ):
            raise
        raise LibraryFileNameConflictError(
            f"The library already has a file named {filename!r}."
        ) from exc
