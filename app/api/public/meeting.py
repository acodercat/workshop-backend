"""The meeting workspace: meetings hosted by the Meeting service, and the
recordings made here on their way to it.

Every endpoint authenticates the usual way. The hosted-meeting ones then
act at Meeting through the credential the sign-in holds, so the two can
never disagree about who the user is.
"""

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.api.dependencies import get_db, get_meeting_clients, get_redis
from app.api.generation_stream import generation_response
from app.api.uploads import read_capped_body
from app.auth import Principal, authenticate_session
from app.errors import (
    MeetingNotFoundError,
    MeetingServiceUnavailableError,
    RecordingTooLargeError,
)
from app.schemas.file import UploadUrlResponse
from app.schemas.meeting import (
    HOSTED_PREFIX,
    AudioLink,
    CaptionLine,
    FlagUpdate,
    GeneratedText,
    GenerationRequest,
    LineTranslation,
    LiveSession,
    LiveStart,
    LiveStream,
    MediaRegistration,
    MediaUploadUrlRequest,
    MeetingDetail,
    MeetingPage,
    MeetingRename,
    MeetingView,
    MinutesDraftRequest,
    MinutesRequest,
    MinutesUpdate,
    RecordingCreated,
    RecordingDetail,
    RecordingFinish,
    RecordingList,
    RecycleBinDeletion,
    RecycleBinDeletionResult,
    TopicList,
    TranscriptLineUpdate,
    TranslationRequest,
    to_remote_id,
)
from app.services.meeting import hosted, live_summary, minutes, recordings, topics
from app.services.meeting.clients import MeetingClients
from app.services.meeting.context import MeetingContext
from app.services.meeting.delegation import DelegationUnavailable, meeting_actor

router = APIRouter()


async def meeting_context(
    principal: Principal = Depends(authenticate_session),
    clients: MeetingClients = Depends(get_meeting_clients),
    redis: aioredis.Redis = Depends(get_redis),
) -> MeetingContext:
    try:
        delegation = await meeting_actor(principal.session_id)
    except DelegationUnavailable as exc:
        # The request authenticated, so the session exists; it just holds
        # nothing to act at Meeting with. Not the user's to fix.
        raise MeetingServiceUnavailableError("This session cannot reach Meeting.") from exc
    return MeetingContext(
        meetings=clients.meetings,
        actor=delegation.actor,
        account_id=delegation.account_id,
        session_id=principal.session_id,
        user_id=principal.user.id,
        redis=redis,
    )


def remote_meeting_id(meeting_id: str = Path(min_length=1, max_length=520)) -> str:
    """Meeting's own id for ``meeting-<id>``."""
    if not meeting_id.startswith(HOSTED_PREFIX) or meeting_id == HOSTED_PREFIX:
        raise MeetingNotFoundError("No such meeting.")
    return to_remote_id(meeting_id)


@router.get("/meetings")
async def list_meetings(
    view: MeetingView = "meetings",
    page: int = Query(default=1, ge=1),
    ctx: MeetingContext = Depends(meeting_context),
) -> MeetingPage:
    return await hosted.list_meetings(ctx, view=view, page=page)


@router.post("/meetings/recycle-bin/deletions")
async def delete_from_recycle_bin(
    body: RecycleBinDeletion,
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> RecycleBinDeletionResult:
    """Permanently delete meetings from the recycle bin, and what this
    deployment kept about them — of each one Meeting did delete, even when
    it fails part-way."""
    deleted: list[str] = []
    try:
        async for remote_id in hosted.delete_from_recycle_bin(ctx, ids=body.ids, page=body.page):
            deleted.append(remote_id)
    finally:
        if deleted:
            await topics.forget(db, ctx.user_id, deleted)
            await db.commit()
    return RecycleBinDeletionResult(deleted=len(deleted))


@router.get("/meetings/{meeting_id}")
async def get_meeting(
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> MeetingDetail:
    return await hosted.meeting_detail(ctx, remote_id)


@router.patch("/meetings/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
async def rename_meeting(
    body: MeetingRename,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> None:
    await hosted.rename(ctx, remote_id, title=body.title, revision=body.revision)


@router.put("/meetings/{meeting_id}/favorite", status_code=status.HTTP_204_NO_CONTENT)
async def set_favorite(
    body: FlagUpdate,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> None:
    await hosted.set_favorite(ctx, remote_id, body.enabled)


@router.put("/meetings/{meeting_id}/trashed", status_code=status.HTTP_204_NO_CONTENT)
async def set_trashed(
    body: FlagUpdate,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> None:
    await hosted.set_trashed(ctx, remote_id, body.enabled)


@router.get("/meetings/{meeting_id}/audio")
async def get_audio(
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> AudioLink:
    return AudioLink(url=await hosted.audio_url(ctx, remote_id))


@router.put("/meetings/{meeting_id}/minutes", status_code=status.HTTP_204_NO_CONTENT)
async def save_minutes(
    body: MinutesUpdate,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> None:
    await hosted.save_minutes(ctx, remote_id, content=body.content, revision=body.revision)


@router.post("/meetings/{meeting_id}/minutes")
async def get_minutes(
    body: MinutesRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> EventSourceResponse:
    """The minutes, written first if there are none — which is why this is
    a POST: it can write to the record. Streamed as they are written
    (:mod:`app.api.generation_stream`); ``done`` carries :class:`Minutes`."""
    return await generation_response(
        minutes.stream_minutes(ctx, db, remote_id, preferred=body.language)
    )


@router.get("/meetings/{meeting_id}/topics")
async def get_topics(
    remote_id: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> TopicList | None:
    """The user's analysis of the meeting's topics, or ``null`` before
    there is one. Read from this deployment: Meeting is not asked."""
    return await topics.read_topics(db, principal.user.id, remote_id)


@router.post("/meetings/{meeting_id}/topics")
async def analyze_topics(
    body: GenerationRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> EventSourceResponse:
    """Analyse the meeting's topics, replacing any earlier analysis.
    Streamed (:mod:`app.api.generation_stream`) so the connection holds while
    the model works; ``done`` carries :class:`TopicList`."""
    return await generation_response(
        topics.stream_topics(ctx, db, remote_id, language=body.language)
    )


@router.put("/meetings/{meeting_id}/transcript/{index}", status_code=status.HTTP_204_NO_CONTENT)
async def save_transcript_line(
    body: TranscriptLineUpdate,
    index: int = Path(ge=0),
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
) -> None:
    await hosted.save_transcript_line(
        ctx,
        remote_id,
        index=index,
        content=body.content,
        speaker_name=body.speaker_name,
        revision=body.revision,
    )


@router.post("/meetings/{meeting_id}/translations")
async def translate_minutes(
    body: TranslationRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> GeneratedText:
    content = await minutes.translate(
        ctx,
        db,
        remote_id,
        language=body.language,
        source_language=body.source_language,
        content=body.content,
    )
    return GeneratedText(content=content)


@router.post("/meetings/{meeting_id}/minutes-drafts")
async def draft_minutes(
    body: MinutesDraftRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> EventSourceResponse:
    """A draft of the minutes, streamed as it is written
    (:mod:`app.api.generation_stream`); ``done`` carries
    :class:`GeneratedText`."""
    return await generation_response(
        minutes.stream_draft(ctx, db, remote_id, template=body.template)
    )


@router.post("/meeting-recordings/live", status_code=status.HTTP_201_CREATED)
async def start_live_recording(
    body: LiveStart,
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> LiveSession:
    """Open Meeting's live interpretation and a recording to capture it.
    The browser connects to the returned stream itself for captions, and
    sends the audio and the finalized lines here."""
    session = await recordings.start_live(ctx, db, body)
    await db.commit()
    return session


@router.post("/meeting-recordings/{recording_id}/streams", status_code=status.HTTP_201_CREATED)
async def reopen_recording_stream(
    recording_id: str,
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> LiveStream:
    """A fresh caption stream for a live recording still being made, once
    the browser lost the one it had. ``recording_conflict`` once closed."""
    return await recordings.reopen_stream(ctx, db, recording_id)


@router.post("/meeting-recordings/upload-urls")
async def create_recording_upload_url(
    body: MediaUploadUrlRequest,
    principal: Principal = Depends(authenticate_session),
) -> UploadUrlResponse:
    """Where the browser uploads a recording file directly to storage."""
    return recordings.upload_url(body)


@router.post("/meeting-recordings/uploads", status_code=status.HTTP_201_CREATED)
async def register_recording_upload(
    body: MediaRegistration,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> RecordingCreated:
    """Queue an uploaded file to be handed to Meeting."""
    recording_id = await recordings.register_upload(
        db, principal.user.id, body, session_id=principal.session_id
    )
    await db.commit()
    return RecordingCreated(id=recording_id)


@router.get("/meeting-recordings")
async def list_recordings(
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> RecordingList:
    """The recordings not yet a meeting — recording, archiving, or failed —
    newest first."""
    return await recordings.list_unsettled(db, principal.user.id)


@router.get("/meeting-recordings/{recording_id}")
async def get_recording(
    recording_id: str,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> RecordingDetail:
    return await recordings.detail(db, principal.user.id, recording_id)


@router.put(
    "/meeting-recordings/{recording_id}/audio/{seq}",
    status_code=status.HTTP_201_CREATED,
    response_class=Response,
    responses={200: {"description": "The same window was already stored."}},
)
async def append_recording_audio(
    request: Request,
    recording_id: str,
    seq: int = Path(ge=0),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """One window of 16 kHz mono 16-bit PCM, the raw body. 201 when stored,
    200 when it repeats a window already stored."""
    pcm = await read_capped_body(
        request,
        recordings.MAX_WINDOW_BYTES,
        too_large=RecordingTooLargeError("An audio window is at most ten seconds."),
    )
    created = await recordings.append_audio(db, principal.user.id, recording_id, seq=seq, pcm=pcm)
    await db.commit()
    return Response(status_code=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


@router.put("/meeting-recordings/{recording_id}/lines/{seq}")
async def add_recording_line(
    body: CaptionLine,
    recording_id: str,
    seq: int = Path(ge=0, lt=100_000),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> LineTranslation:
    translation = await recordings.add_line(ctx, db, recording_id, seq=seq, line=body)
    await db.commit()
    return LineTranslation(translation=translation)


@router.post("/meeting-recordings/{recording_id}/summaries")
async def write_live_summary(
    body: GenerationRequest,
    recording_id: str,
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> EventSourceResponse:
    """The next version of a live recording's running summary, from the
    lines no version has taken in yet — or the latest one, when there are
    none. Streamed as it is written (:mod:`app.api.generation_stream`);
    ``done`` carries :class:`LiveSummary`."""
    return await generation_response(
        live_summary.stream_summary(ctx, db, recording_id, language=body.language)
    )


@router.post("/meeting-recordings/{recording_id}/finish", status_code=status.HTTP_202_ACCEPTED)
async def finish_recording(
    body: RecordingFinish,
    recording_id: str,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    await recordings.finish(db, principal.user.id, recording_id, units=body.units)
    await db.commit()


@router.delete("/meeting-recordings/{recording_id}", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_recording(
    recording_id: str,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a failed recording, then its upload. Any other is
    ``recording_conflict``."""
    media_key = await recordings.dismiss(db, principal.user.id, recording_id)
    await db.commit()
    if media_key:
        await recordings.release_upload(media_key)


@router.post("/meeting-recordings/{recording_id}/retry", status_code=status.HTTP_202_ACCEPTED)
async def retry_recording(
    recording_id: str,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    await recordings.retry(db, principal.user.id, recording_id, session_id=principal.session_id)
    await db.commit()
