"""Copies of a session's deliverables the user edited in the browser.

The browser uploads the first save through ``/sessions/upload-url`` like
any attachment; :func:`save` binds that upload to the session as an
``UPLOAD`` row that names the deliverable it was edited from. Later saves
replace the copy's bytes in place (:func:`overwrite_url`) and :func:`save`
it again. The original is never touched. Nothing here commits; the caller
owns the transaction.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import FileNotEditableError
from app.models.session_files import SessionFile, SessionFileOrigin
from app.schemas.file import UploadUrlResponse
from app.schemas.session import EditedFileCreate, EditedFileUploadUrlRequest
from app.services import file_storage
from app.services.session.files import assert_files_owned_by, owned_session_file


async def save(
    db: AsyncSession, *, user_id: int, session_id: uuid.UUID, body: EditedFileCreate
) -> SessionFile:
    """Bind ``body.upload`` to the caller's session as an edited copy of
    ``body.source_file_key``.

    The source must be a deliverable or an earlier copy of one; the copy
    is filed under the original either way. Sending the same copy again
    returns the row it made, with the size its bytes have now.

    Raises :class:`~app.errors.SessionNotFoundError` /
    :class:`~app.errors.FileNotInSessionError` for a source not in one of
    the caller's sessions, :class:`~app.errors.FileNotEditableError`,
    :class:`~app.errors.FileNotOwnedError` for an upload someone else
    holds, and the storage errors of :func:`file_storage.confirmed_sizes`
    and :func:`file_storage.retain`.
    """
    source = await owned_session_file(
        db, user_id=user_id, session_id=session_id, file_key=body.source_file_key
    )
    if source.origin != SessionFileOrigin.DELIVERABLE and source.edited_from is None:
        raise FileNotEditableError("Only a deliverable or a copy of one can be edited.")
    original = source.edited_from or source.file_key

    upload = body.upload
    bound = await db.scalar(
        select(SessionFile).where(
            SessionFile.session_id == session_id, SessionFile.file_key == upload.file_key
        )
    )
    if bound is not None:
        if bound.edited_from != original:
            raise FileNotEditableError("The copy is already another file of this session.")
        (bound.size_bytes,) = await file_storage.confirmed_sizes(
            file_storage.SESSION_FILE_POLICY, [bound.file_key]
        )
        return bound

    await assert_files_owned_by(db, user_id=user_id, file_keys=[upload.file_key])
    (size,) = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [upload.file_key]
    )
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, [upload.file_key])
    copy = SessionFile(
        session_id=session_id,
        user_id=user_id,
        file_key=upload.file_key,
        origin=SessionFileOrigin.UPLOAD,
        filename=upload.filename,
        mime_type=upload.mime_type,
        size_bytes=size,
        edited_from=original,
    )
    db.add(copy)
    await db.flush()
    return copy


async def overwrite_url(
    db: AsyncSession, *, user_id: int, session_id: uuid.UUID, body: EditedFileUploadUrlRequest
) -> UploadUrlResponse:
    """A presigned PUT that replaces the bytes of the caller's edited copy
    ``body.file_key``. Only a copy: a deliverable or an attachment is never
    written over.

    Raises what :func:`save` does for a file not in the caller's session or
    not a copy, and :class:`~app.errors.FileTooLargeError` past the cap.
    """
    copy = await owned_session_file(
        db, user_id=user_id, session_id=session_id, file_key=body.file_key
    )
    if copy.edited_from is None:
        raise FileNotEditableError("Only an edited copy is written over.")
    return file_storage.generate_overwrite_url(
        copy.file_key, body.size_bytes, file_storage.SESSION_FILE_POLICY
    )


async def list_for_session(db: AsyncSession, session_id: uuid.UUID) -> list[SessionFile]:
    """The session's edited copies, oldest first."""
    rows = await db.scalars(
        select(SessionFile)
        .where(SessionFile.session_id == session_id, SessionFile.edited_from.is_not(None))
        .order_by(SessionFile.created_at, SessionFile.id)
    )
    return list(rows)
