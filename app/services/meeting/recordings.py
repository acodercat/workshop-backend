"""Making recordings — live or uploaded — that are archived to Meeting.

The request-side half: starting a live recording, taking its audio and
caption lines, reopening its caption stream, closing it, registering an
upload, retrying or dismissing a failure, and reading a recording's state
or the list of those still on their way. Handing the closed recording to
Meeting is the background half, :mod:`app.workers.meeting_archiver`.

The caller commits. Two functions end the transaction themselves, because
they call Meeting afterwards and a pooled connection must not idle in a
transaction for that long: :func:`reopen_stream` ends its read, and
:func:`add_line` commits the line before asking for its translation.
"""

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    FileNotUploadedError,
    FileTooLargeError,
    RecordingConflictError,
    RecordingMediaUnsupportedError,
    RecordingNotFoundError,
    RecordingTooLargeError,
    RecordingWindowInvalidError,
)
from app.integrations.meeting.output import OutputError
from app.integrations.meeting.transport import (
    MeetingRateLimited,
    MeetingRefused,
    MeetingUnavailable,
)
from app.models.meeting_recording import (
    ArchiveState,
    CaptionTarget,
    MeetingLiveSummary,
    MeetingRecording,
    MeetingRecordingLine,
    MeetingRecordingWindow,
    RecordingKind,
    RecordingStatus,
)
from app.schemas.file import UploadUrlResponse
from app.schemas.meeting import (
    CaptionLine,
    LiveSession,
    LiveStart,
    LiveStream,
    LiveSummary,
    MediaRegistration,
    MediaUploadUrlRequest,
    RecordingDetail,
    RecordingList,
    RecordingSummary,
    StoredLine,
    TranscriptLine,
    to_hosted_id,
)
from app.services import file_storage
from app.services.meeting import terms
from app.services.meeting.context import MeetingContext, meeting_errors
from config import settings

# 16 kHz mono 16-bit PCM.
SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2
# The largest window the browser sends: ten seconds.
MAX_WINDOW_BYTES = SAMPLE_RATE * BYTES_PER_SAMPLE * 10
# A caption's translation is a convenience during the meeting: when Meeting
# cannot give one now, the line is kept without it.
_TRANSLATION_CAN_WAIT = (MeetingUnavailable, MeetingRefused, MeetingRateLimited, OutputError)
# The recordings the list shows: those not yet a meeting. An archived one is
# a meeting in Meeting's list from then on.
_UNSETTLED = (RecordingStatus.RECORDING, RecordingStatus.ARCHIVING, RecordingStatus.FAILED)
# Most recordings the list answers with, newest first.
MAX_LISTED_RECORDINGS = 50

logger = logging.getLogger(__name__)


def _parse_id(recording_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(recording_id)
    except ValueError:
        raise RecordingNotFoundError("No such recording.") from None


async def owned(
    db: AsyncSession,
    user_id: int,
    recording_id: str,
    *,
    kind: RecordingKind | None = None,
    for_update: bool = False,
) -> MeetingRecording:
    """The user's recording (of ``kind``, when given), or
    :class:`RecordingNotFoundError` — for any other user's too."""
    query = select(MeetingRecording).where(
        MeetingRecording.id == _parse_id(recording_id), MeetingRecording.user_id == user_id
    )
    if kind is not None:
        query = query.where(MeetingRecording.kind == kind)
    if for_update:
        query = query.with_for_update()
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None:
        raise RecordingNotFoundError("No such recording.")
    return row


def _retryable(row: MeetingRecording) -> bool:
    """Whether retrying can help: a failure whose cause may have passed — a
    lost session can, no speech cannot."""
    return row.status == RecordingStatus.FAILED and row.error is not None and not row.error.final


async def list_unsettled(db: AsyncSession, user_id: int) -> RecordingList:
    """The user's recordings not yet a meeting: still recording, archiving,
    or failed and not yet dismissed."""
    rows = (
        await db.execute(
            select(MeetingRecording)
            .where(MeetingRecording.user_id == user_id, MeetingRecording.status.in_(_UNSETTLED))
            .order_by(MeetingRecording.created_at.desc())
            .limit(MAX_LISTED_RECORDINGS)
        )
    ).scalars()
    return RecordingList(items=[_summary(row) for row in rows])


def _summary(row: MeetingRecording) -> RecordingSummary:
    """What the list and the detail both show of ``row``."""
    return RecordingSummary(
        id=str(row.id),
        kind=row.kind,
        status=row.status,
        title=row.title,
        time=row.meeting_time,
        error=row.error,
        retryable=_retryable(row),
    )


async def detail(db: AsyncSession, user_id: int, recording_id: str) -> RecordingDetail:
    row = await owned(db, user_id, recording_id)
    lines = (
        await db.execute(
            select(MeetingRecordingLine)
            .where(MeetingRecordingLine.recording_id == row.id)
            .order_by(MeetingRecordingLine.seq)
        )
    ).scalars()
    by_terms = await terms.corrector(db, user_id)
    return RecordingDetail(
        **_summary(row).model_dump(),
        notes=row.notes,
        units=row.units,
        target=row.target,
        transcript=[
            TranscriptLine(
                speaker="",
                text=by_terms.correct(line.text),
                translation=line.translation or "",
                start_ms=line.start_ms,
            )
            for line in lines
        ],
        live_summary=await latest_live_summary(db, row.id),
        archived_meeting_id=(
            to_hosted_id(row.archived_meeting_id) if row.archived_meeting_id else None
        ),
    )


async def latest_live_summary(db: AsyncSession, recording_id: uuid.UUID) -> LiveSummary | None:
    """The latest version of a live recording's running summary
    (:mod:`app.services.meeting.live_summary`), if one was written."""
    row = (
        await db.execute(
            select(MeetingLiveSummary)
            .where(MeetingLiveSummary.recording_id == recording_id)
            .order_by(MeetingLiveSummary.version.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return LiveSummary.model_validate(row, from_attributes=True) if row else None


async def _open_stream(
    ctx: MeetingContext, *, title: str, notes: str, meeting_time: datetime
) -> LiveStream:
    """Open a Meeting live-interpretation stream for captions. It is not
    kept: the recording is archived from the audio stored here, so a stream
    is only ever the browser's way to captions."""
    async with meeting_errors(ctx):
        stream = await ctx.meetings.create_streaming(
            ctx.actor,
            creator_id=ctx.account_id,
            name=title,
            remark=notes,
            time_sec=int(meeting_time.timestamp()),
        )
    return LiveStream(meeting_id=stream.meeting_id, websocket_url=stream.websocket_url)


async def start_live(ctx: MeetingContext, db: AsyncSession, body: LiveStart) -> LiveSession:
    """Open Meeting's live stream and the recording that will capture it.

    Meeting first: it cannot be undone as part of the local transaction, so
    a failure there leaves nothing behind here, while the reverse order
    would leave a recording with no stream.
    """
    meeting_time = body.meeting_time or datetime.now(UTC)
    stream = await _open_stream(ctx, title=body.title, notes=body.notes, meeting_time=meeting_time)
    row = MeetingRecording(
        user_id=ctx.user_id,
        identity_session_id=ctx.session_id,
        kind=RecordingKind.LIVE,
        status=RecordingStatus.RECORDING,
        title=body.title,
        notes=body.notes,
        meeting_time=meeting_time,
        target=body.target,
    )
    db.add(row)
    await db.flush()
    return LiveSession(id=str(row.id), stream=stream)


async def reopen_stream(ctx: MeetingContext, db: AsyncSession, recording_id: str) -> LiveStream:
    """A fresh caption stream for a live recording still being made — the
    browser's way back to captions after its stream was lost. The audio is
    unaffected: it never went through the stream."""
    row = await owned(db, ctx.user_id, recording_id, kind=RecordingKind.LIVE)
    if row.status != RecordingStatus.RECORDING:
        raise RecordingConflictError("The recording is closed.")
    # Read before the Meeting call, which must not hold the connection's
    # transaction open.
    title, notes, meeting_time = row.title, row.notes, row.meeting_time
    await db.rollback()
    return await _open_stream(ctx, title=title, notes=notes, meeting_time=meeting_time)


async def append_audio(
    db: AsyncSession, user_id: int, recording_id: str, *, seq: int, pcm: bytes
) -> bool:
    """Store one audio window of whole samples. Returns whether it was new.

    Windows must arrive in order. A window sent again — a retry after a
    lost response — is accepted if it is the same bytes, and refused if
    it is not, because then two different recordings claim one position.
    """
    if not pcm or len(pcm) % BYTES_PER_SAMPLE:
        raise RecordingWindowInvalidError("An audio window is whole 16-bit samples.")
    row = await owned(db, user_id, recording_id, kind=RecordingKind.LIVE, for_update=True)
    if seq < row.units:
        stored = (
            await db.execute(
                select(MeetingRecordingWindow.pcm).where(
                    MeetingRecordingWindow.recording_id == row.id,
                    MeetingRecordingWindow.seq == seq,
                )
            )
        ).scalar_one_or_none()
        if stored != pcm:
            raise RecordingConflictError("A different window was already stored here.")
        return False
    if row.status != RecordingStatus.RECORDING or seq != row.units:
        raise RecordingConflictError("The recording is closed, or a window is missing.")
    if row.samples * BYTES_PER_SAMPLE + len(pcm) > settings.meeting_max_audio_bytes:
        raise RecordingTooLargeError("The recording has reached its size limit.")
    db.add(MeetingRecordingWindow(recording_id=row.id, seq=seq, pcm=pcm))
    row.units += 1
    row.samples += len(pcm) // BYTES_PER_SAMPLE
    row.updated_at = datetime.now(UTC)
    await db.flush()
    return True


async def add_line(
    ctx: MeetingContext, db: AsyncSession, recording_id: str, *, seq: int, line: CaptionLine
) -> StoredLine:
    """Store a finalized caption line, as heard, and answer it as the
    user's terms spell it with its translation — ``None`` if Meeting could
    not translate it now.

    Idempotent by ``seq``; the same position with different content is a
    conflict. Translation failures do not fail the request — the caption
    is what matters during a meeting — except a lost session, which would
    fail every later request too. So the line is committed before Meeting
    is asked; the translation is the caller's to commit.
    """
    row = await owned(db, ctx.user_id, recording_id, kind=RecordingKind.LIVE)
    # A live recording always has a target; the column allows none for uploads.
    if row.status != RecordingStatus.RECORDING or row.target is None:
        raise RecordingConflictError("The recording is closed.")
    target = row.target
    await db.execute(
        insert(MeetingRecordingLine)
        .values(recording_id=row.id, seq=seq, start_ms=line.start_ms, text=line.text)
        .on_conflict_do_nothing()
    )
    stored = (
        await db.execute(
            select(MeetingRecordingLine).where(
                MeetingRecordingLine.recording_id == row.id, MeetingRecordingLine.seq == seq
            )
        )
    ).scalar_one()
    # Read the terms in this transaction too: the commit then hands the
    # connection back before Meeting is asked.
    corrector = await terms.corrector(db, ctx.user_id)
    await db.commit()
    if stored.text != line.text or stored.start_ms != line.start_ms:
        raise RecordingConflictError("A different line was already stored here.")
    text = corrector.correct(line.text)
    if stored.translation:
        return StoredLine(text=text, translation=stored.translation)

    async with meeting_errors(ctx):
        try:
            translation = await ctx.meetings.translate_line(
                ctx.actor, text=text, target=target.value
            )
        except _TRANSLATION_CAN_WAIT:
            return StoredLine(text=text, translation=None)
    await db.execute(
        update(MeetingRecordingLine)
        .where(MeetingRecordingLine.recording_id == row.id, MeetingRecordingLine.seq == seq)
        .values(translation=translation)
    )
    return StoredLine(text=text, translation=translation)


async def set_target(
    db: AsyncSession, user_id: int, recording_id: str, *, target: CaptionTarget
) -> None:
    """Translate a live recording's lines into ``target`` from now on.
    ``recording_conflict`` once it is closed."""
    row = await owned(db, user_id, recording_id, kind=RecordingKind.LIVE, for_update=True)
    if row.status != RecordingStatus.RECORDING:
        raise RecordingConflictError("The recording is closed.")
    row.target = target
    row.updated_at = datetime.now(UTC)
    await db.flush()


async def finish(db: AsyncSession, user_id: int, recording_id: str, *, units: int) -> None:
    """Close a live recording and queue it for archiving. ``units`` must be
    exactly the windows that arrived, so nothing the browser recorded is
    silently missing from what Meeting receives."""
    row = await owned(db, user_id, recording_id, kind=RecordingKind.LIVE, for_update=True)
    if row.status != RecordingStatus.RECORDING or row.units != units:
        raise RecordingConflictError("The recording is closed, or audio is missing.")
    row.status = RecordingStatus.ARCHIVING
    row.updated_at = datetime.now(UTC)
    await db.flush()


async def retry(
    db: AsyncSession, user_id: int, recording_id: str, *, session_id: uuid.UUID
) -> None:
    """Queue a failed recording again, acting as the session that asks —
    the one it had may be what failed.

    A request to Meeting whose outcome was lost (``ArchiveState.REQUESTED``)
    is forgotten here: the user asking again is their answer to it."""
    row = await owned(db, user_id, recording_id, for_update=True)
    if not _retryable(row):
        raise RecordingConflictError("This recording cannot be retried.")
    row.status = RecordingStatus.ARCHIVING
    row.archive_state = ArchiveState.NOT_REQUESTED
    row.error = None
    row.lease_until = None
    row.lease_token = None
    row.identity_session_id = session_id
    row.updated_at = datetime.now(UTC)
    await db.flush()


async def dismiss(db: AsyncSession, user_id: int, recording_id: str) -> str | None:
    """Delete a failed recording — the user giving up on it, retryable or
    not. Its windows and lines go with it (``ON DELETE CASCADE``). Returns
    its uploaded object's key, for the caller to :func:`release_upload`
    after the commit."""
    row = await owned(db, user_id, recording_id, for_update=True)
    if row.status != RecordingStatus.FAILED:
        raise RecordingConflictError("Only a failed recording can be dismissed.")
    media_key = row.media_key
    await db.delete(row)
    await db.flush()
    return media_key


async def release_upload(media_key: str) -> None:
    """Delete an uploaded recording no row points at any more — dismissed,
    or handed to Meeting for good. Called after the commit that let it go:
    best-effort, since a failure leaves an orphan in the bucket, which costs
    storage, not correctness."""
    try:
        await asyncio.to_thread(file_storage.delete, file_storage.MEETING_MEDIA_POLICY, media_key)
    except Exception:
        logger.warning("could not delete released upload %s", media_key, exc_info=True)


def media_extension(filename: str) -> str:
    return os.path.splitext(filename)[1].lower()


def _require_media(filename: str) -> None:
    if media_extension(filename) not in file_storage.MEETING_MEDIA_POLICY.allowed_types:
        raise RecordingMediaUnsupportedError("Only audio and video recordings can be uploaded.")


def _require_size(filename: str, size_bytes: int) -> None:
    """Hold a recording to its kind's cap — video or audio, by the type
    its extension has in the policy's table."""
    media_type = file_storage.MEETING_MEDIA_POLICY.allowed_types[media_extension(filename)]
    cap = (
        settings.meeting_max_video_bytes
        if media_type.startswith("video/")
        else settings.meeting_max_audio_bytes
    )
    if size_bytes > cap:
        raise FileTooLargeError(size_bytes, cap)


def upload_url(body: MediaUploadUrlRequest) -> UploadUrlResponse:
    """Where the browser uploads a recording file directly to storage."""
    _require_media(body.filename)
    _require_size(body.filename, body.size_bytes)
    return file_storage.generate_upload_url(
        body.filename, body.size_bytes, file_storage.MEETING_MEDIA_POLICY
    )


async def register_upload(
    db: AsyncSession, user_id: int, body: MediaRegistration, *, session_id: uuid.UUID
) -> str:
    """Turn an uploaded object into a recording queued for archiving.

    The object must exist and fit the size cap (read back from storage —
    the browser's claim is not trusted), and its orphan tag is cleared
    *before* the row is written: a recording must never exist whose file
    the bucket's cleanup rule may still delete. Clearing is idempotent, so
    a retry after a failure here is safe.
    """
    _require_media(body.filename)
    policy = file_storage.MEETING_MEDIA_POLICY
    if not body.file_key.startswith(policy.key_prefix + "/"):
        raise FileNotUploadedError("That file was not uploaded as a recording.")
    [size_bytes] = await file_storage.confirmed_sizes(policy, [body.file_key])
    _require_size(body.filename, size_bytes)
    await file_storage.clear_orphan_tags(policy, [body.file_key])
    recording_id = (
        await db.execute(
            insert(MeetingRecording)
            .values(
                user_id=user_id,
                identity_session_id=session_id,
                kind=RecordingKind.UPLOAD,
                status=RecordingStatus.ARCHIVING,
                title=body.title,
                notes=body.notes,
                meeting_time=body.meeting_time or datetime.now(UTC),
                media_key=body.file_key,
                media_name=body.filename,
                duration_seconds=body.duration_seconds,
            )
            .on_conflict_do_nothing()
            .returning(MeetingRecording.id)
        )
    ).scalar_one_or_none()
    if recording_id is None:
        raise RecordingConflictError("This upload is already a recording.")
    return str(recording_id)
