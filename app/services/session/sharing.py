"""Snapshot boundaries and the lifetime of their private file copies."""

import asyncio
import logging
import os
import uuid

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import cast, delete, func, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    FileNotInSessionError,
    FileRetentionFailedError,
    GenerationInProgressError,
    ShareSnapshotChangedError,
)
from app.models.message import Message
from app.models.session import Session, SessionStatus
from app.models.session_files import SessionFile
from app.models.session_share import SessionShare
from app.services import file_storage
from app.services.session.files import assert_file_belongs_to_session

logger = logging.getLogger(__name__)

# A long-running task can accumulate hundreds of files. Bound the number
# of storage requests one share can occupy at once.
_COPY_BATCH_SIZE = 8


async def latest_message_id(db: AsyncSession, session_id: uuid.UUID) -> int | None:
    return await db.scalar(select(func.max(Message.id)).where(Message.session_id == session_id))


async def confirm_snapshot(
    db: AsyncSession, session: Session, expected_message_id: str | None
) -> int:
    """Called under the same session lock as enqueue, before replacing any link."""
    if session.status is SessionStatus.RUNNING:
        raise GenerationInProgressError("Wait for the turn to finish before sharing.")
    latest = await latest_message_id(db, session.id)
    if latest is None or str(latest) != expected_message_id or session.status is SessionStatus.IDLE:
        raise ShareSnapshotChangedError("Review the latest messages before sharing.")
    return latest


async def snapshot_file_keys(db: AsyncSession, session_id: uuid.UUID, through: int) -> list[str]:
    # Only the wire's structured block attachments count. Never infer grants
    # from text, tool arguments, or the session's pending uploads. Extract in
    # Postgres so a long conversation's entire transcript needn't travel here.
    attachments = (
        select(
            func.jsonb_path_query(
                Message.blocks, cast("$[*].files[*]", JSONPATH), type_=JSONB
            ).label("file")
        )
        .where(Message.session_id == session_id, Message.id <= through)
        .cte("attachments")
    )
    # Older Office files can name a separate PDF preview.
    references = select(attachments.c.file["file_key"].astext).union_all(
        select(attachments.c.file["preview_file_key"].astext)
    )
    keys = await db.scalars(
        select(SessionFile.file_key).where(
            SessionFile.session_id == session_id,
            SessionFile.file_key.in_(references),
        )
    )
    return list(keys)


async def copy_snapshot_files(keys: list[str]) -> dict[str, str]:
    """Freeze bytes, not just names: a later PUT can reuse an original key."""
    prefix = f"share-snapshots/{uuid.uuid4()}"
    copies: dict[str, str] = {}
    try:
        for start in range(0, len(keys), _COPY_BATCH_SIZE):
            # The preview signer checks the original extension. Never use a
            # public link token as an object prefix (URLs leave the app).
            batch = {
                key: f"{prefix}/{index}{os.path.splitext(key)[1]}"
                for index, key in enumerate(keys[start : start + _COPY_BATCH_SIZE], start)
            }
            copies.update(batch)
            pending = asyncio.gather(
                *(
                    asyncio.to_thread(
                        file_storage.copy, file_storage.SESSION_FILE_POLICY, key, target
                    )
                    for key, target in batch.items()
                ),
                return_exceptions=True,
            )
            # A thread can still finish its PUT after a cancelled await.
            # Drain the batch before deleting any partial copies.
            try:
                results = await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                raise
            for result in results:
                if isinstance(result, BaseException):
                    raise result
    except BaseException as exc:
        await discard_snapshot_files(copies)
        if isinstance(exc, (BotoCoreError, ClientError)):
            raise FileRetentionFailedError("Could not save the shared files.") from exc
        raise
    return copies


async def discard_snapshot_files(copies: dict[str, str]) -> None:
    """Only ever delete private copies, never the user's original assets."""
    for key in copies.values():
        try:
            await asyncio.to_thread(file_storage.delete, file_storage.SESSION_FILE_POLICY, key)
        except (BotoCoreError, ClientError):
            logger.warning("Failed to delete snapshot file %s", key, exc_info=True)


async def remove_share(db: AsyncSession, session_id: uuid.UUID) -> dict[str, str]:
    """Stage revocation; the caller discards the old files only after commit."""
    files = await db.scalar(
        delete(SessionShare)
        .where(SessionShare.session_id == session_id)
        .returning(SessionShare.snapshot_files)
    )
    return files or {}


async def shared_file_key(db: AsyncSession, share: SessionShare, file_key: str) -> str:
    """One authorization rule for downloads and inline previews."""
    await assert_file_belongs_to_session(db, session_id=share.session_id, file_key=file_key)
    if not share.is_snapshot:
        return file_key
    if file_key not in share.snapshot_files:
        raise FileNotInSessionError("File not included in this snapshot.")
    return share.snapshot_files[file_key]
