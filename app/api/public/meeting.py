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
    AudioLink,
    CaptionLine,
    FlagUpdate,
    GenerationRequest,
    LiveSession,
    LiveStart,
    LiveStream,
    MatterLink,
    MatterList,
    MatterSuggestions,
    MediaRegistration,
    MediaUploadUrlRequest,
    MeetingConversation,
    MeetingDetail,
    MeetingPage,
    MeetingRename,
    MeetingView,
    Minutes,
    MinutesBackup,
    MinutesDraftRequest,
    MinutesRequest,
    MinutesRestore,
    MinutesUpdate,
    RecordingCreated,
    RecordingDetail,
    RecordingFinish,
    RecordingList,
    RecordingUpdate,
    RecycleBinDeletion,
    RecycleBinDeletionResult,
    StoredLine,
    TermCorrectionApply,
    TermCorrections,
    TranscriptLineUpdate,
    TranslationRequest,
    is_hosted_id,
    to_remote_id,
)
from app.services.meeting import (
    conversation,
    hosted,
    live_summary,
    matters,
    minutes,
    minutes_backup,
    minutes_branding,
    recordings,
    terms,
    topics,
    trash_favorite,
)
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
    if not is_hosted_id(meeting_id):
        raise MeetingNotFoundError("No such meeting.")
    return to_remote_id(meeting_id)


@router.get("/meetings")
async def list_meetings(
    view: MeetingView = "meetings",
    page: int = Query(default=1, ge=1),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> MeetingPage:
    return await hosted.list_meetings(ctx, db, view=view, page=page)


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
        async for remote_id in hosted.delete_from_recycle_bin(
            ctx, db, ids=body.ids, page=body.page
        ):
            deleted.append(remote_id)
    finally:
        if deleted:
            await topics.forget(db, ctx.user_id, deleted)
            await matters.forget(db, ctx.user_id, deleted)
            await minutes_backup.forget(db, ctx.user_id, deleted)
            await minutes_branding.forget(db, ctx.user_id, deleted)
            await trash_favorite.forget(db, ctx.user_id, deleted)
            await db.commit()
    return RecycleBinDeletionResult(deleted=len(deleted))


@router.get("/meetings/{meeting_id}")
async def get_meeting(
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> MeetingDetail:
    return await hosted.meeting_detail(ctx, db, remote_id)


@router.patch("/meetings/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
async def rename_meeting(
    body: MeetingRename,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    await hosted.rename(ctx, remote_id, title=body.title, revision=body.revision)
    await matters.rename(db, ctx.user_id, remote_id, body.title)
    await db.commit()


@router.put("/meetings/{meeting_id}/favorite", status_code=status.HTTP_204_NO_CONTENT)
async def set_favorite(
    body: FlagUpdate,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    await hosted.set_favorite(ctx, db, remote_id, body.enabled)
    await db.commit()


@router.put("/meetings/{meeting_id}/trashed", status_code=status.HTTP_204_NO_CONTENT)
async def set_trashed(
    body: FlagUpdate,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    await hosted.set_trashed(ctx, db, remote_id, body.enabled)
    await db.commit()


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
    db: AsyncSession = Depends(get_db),
) -> None:
    """Save the minutes, keeping those replaced to restore
    (:mod:`app.services.meeting.minutes_backup`)."""
    await minutes_backup.save_minutes(
        ctx,
        db,
        remote_id,
        content=body.content,
        language=body.language,
        revision=body.revision,
        expected_logo=body.expected_logo,
        logo=body.logo if "logo" in body.model_fields_set else "keep",
    )
    await db.commit()


@router.get("/meetings/{meeting_id}/minutes/backup")
async def get_minutes_backup(
    remote_id: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> MinutesBackup | None:
    """The minutes the user's last save replaced, or ``null`` when there
    are none to restore."""
    return await minutes_backup.read_backup(db, principal.user.id, remote_id)


@router.post("/meetings/{meeting_id}/minutes/restorations", status_code=status.HTTP_204_NO_CONTENT)
async def restore_minutes(
    body: MinutesRestore,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Put back the minutes the user's last save replaced; those replaced
    now are kept in turn."""
    await minutes_backup.restore(
        ctx, db, remote_id, revision=body.revision, expected_logo=body.expected_logo
    )
    await db.commit()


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


@router.get("/meetings/{meeting_id}/conversation")
async def get_meeting_conversation(
    meeting_id: str,
    _: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> MeetingConversation:
    """The conversation the meeting's Q&A tab continues: the user's latest
    one that asked about the meeting. Read from this deployment: Meeting
    is not asked."""
    return MeetingConversation(
        session_id=await conversation.latest(db, principal.user.id, meeting_id)
    )


@router.get("/meetings/{meeting_id}/matters")
async def get_matters(
    remote_id: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> MatterList:
    """The user's matters the meeting is linked into. Read from this
    deployment: Meeting is not asked."""
    return await matters.read_matters(db, principal.user.id, remote_id)


@router.get("/meetings/{meeting_id}/matter-suggestions")
async def get_matter_suggestions(
    page: int = Query(1, ge=1, le=matters.SCAN_PAGES),
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> MatterSuggestions:
    """Meetings to link to this one, found by its topics in one page of the
    user's recent meetings; the answer names the page to read next."""
    return await matters.find_suggestions(ctx, db, remote_id, page)


@router.post("/meetings/{meeting_id}/matters")
async def link_meetings(
    body: MatterLink,
    remote_id: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> MatterList:
    """Link meetings to this one as a matter — the user's matter of that
    name when there is one. Answers the meeting's matters as they now are."""
    await matters.link(db, principal.user.id, remote_id, body)
    await db.commit()
    return await matters.read_matters(db, principal.user.id, remote_id)


@router.delete("/meetings/{meeting_id}/matters/{matter_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_meeting(
    matter_id: int,
    remote_id: str = Depends(remote_meeting_id),
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Take this meeting out of a matter; a matter left with one meeting
    goes."""
    await matters.unlink(db, principal.user.id, remote_id, matter_id)
    await db.commit()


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
        rename_speaker=body.rename_speaker,
        revision=body.revision,
    )


@router.get("/meetings/{meeting_id}/term-corrections")
async def get_term_corrections(
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> TermCorrections:
    """The transcript lines the user's terms would correct."""
    return await terms.preview_corrections(ctx, db, remote_id)


@router.post("/meetings/{meeting_id}/term-corrections", status_code=status.HTTP_204_NO_CONTENT)
async def apply_term_corrections(
    body: TermCorrectionApply,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Correct the chosen transcript lines by the user's terms."""
    await terms.apply_corrections(ctx, db, remote_id, lines=body.lines, revision=body.revision)


@router.post("/meetings/{meeting_id}/translations")
async def translate_minutes(
    body: TranslationRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db),
) -> Minutes:
    """The minutes in another language; a translation of the stored minutes
    is stored, so the answer's revision is the record's after it."""
    return await minutes.translate(
        ctx,
        db,
        remote_id,
        language=body.language,
        source_language=body.source_language,
        content=body.content,
    )


@router.post("/meetings/{meeting_id}/minutes-drafts")
async def draft_minutes(
    body: MinutesDraftRequest,
    remote_id: str = Depends(remote_meeting_id),
    ctx: MeetingContext = Depends(meeting_context),
    db: AsyncSession = Depends(get_db, scope="function"),
) -> EventSourceResponse:
    """A draft of the minutes, streamed as it is written
    (:mod:`app.api.generation_stream`); ``done`` carries
    :class:`MinutesDraft`."""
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
) -> StoredLine:
    line = await recordings.add_line(ctx, db, recording_id, seq=seq, line=body)
    await db.commit()
    return line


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


@router.patch("/meeting-recordings/{recording_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_recording(
    body: RecordingUpdate,
    recording_id: str,
    principal: Principal = Depends(authenticate_session),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Translate a live recording's lines into another language from now on."""
    await recordings.set_target(db, principal.user.id, recording_id, target=body.target)
    await db.commit()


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
    """Delete a failed recording, then its upload, or discard a live one
    still recording. Any other is ``recording_conflict``."""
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
