"""Authenticated transcription of short dictation clips."""

import asyncio
import logging

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import ClientDisconnect

from app.api.dependencies import get_db
from app.api.uploads import read_capped_body
from app.auth import authenticate_and_get_user
from app.database import release_connection
from app.errors import (
    SpeechAudioInvalidError,
    SpeechAudioTooLargeError,
    SpeechBusyError,
    SpeechUnavailableError,
)
from app.rate_limit import limiter
from app.schemas.speech import SpeechTranscript
from app.services.speech import check_clip, transcribe
from config import settings

logger = logging.getLogger(__name__)

router = APIRouter()
_in_flight = 0
# The web proxy buffers the clip before relaying it, so this bounds a stalled
# relay, not the user's uplink.
_UPLOAD_DEADLINE_SECONDS = 10
# Previews are disposable. Bound their cost independently of five-minute
# clips: a WAV header plus 12 s of 16 kHz mono PCM16, the longest window the
# workspace sends (``MAX_WINDOW`` in its ``lib/speech/voice-preview.ts``).
_PREVIEW_BYTES = 44 + 12 * 16_000 * 2
_PREVIEW_DEADLINE_SECONDS = 6


async def _read_clip(request: Request, *, preview: bool) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "audio/wav":
        raise SpeechAudioInvalidError("Expected 16 kHz mono PCM WAV.")
    limit = settings.speech_max_audio_bytes
    clip = await read_capped_body(
        request,
        min(limit, _PREVIEW_BYTES) if preview else limit,
        too_large=SpeechAudioTooLargeError("The recording is too long."),
    )
    check_clip(clip)
    return clip


_WAV_BODY = {
    "requestBody": {
        "required": True,
        "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
    },
}


@router.post(
    "/speech/transcribe",
    dependencies=[Depends(authenticate_and_get_user)],
    openapi_extra=_WAV_BODY,
)
@limiter.limit("20/minute")
async def transcribe_speech(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> SpeechTranscript:
    """Transcribe one short recording."""
    return await _recognize(request, response, db, preview=False)


@router.post(
    "/speech/preview",
    dependencies=[Depends(authenticate_and_get_user)],
    openapi_extra=_WAV_BODY,
)
@limiter.limit("60/minute")
async def preview_speech(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> SpeechTranscript:
    """Best-effort transcription while the microphone is still open."""
    return await _recognize(request, response, db, preview=True)


async def _recognize(
    request: Request, response: Response, db: AsyncSession, *, preview: bool
) -> SpeechTranscript:
    # Auth shares this request's session. Don't hold its connection while
    # receiving the upload or waiting for the speech provider.
    await release_connection(db)
    # One event loop per worker, no await between checking and taking a slot.
    # Limit the upload as well as the provider call; don't queue audio in RAM.
    global _in_flight
    # A preview must never take the last slot when there is more than one:
    # stop can arrive while an abandoned preview is still running upstream.
    # A single slot is shared; there is nothing to reserve.
    capacity = settings.speech_max_in_flight_per_worker
    limit = capacity - 1 if preview and capacity > 1 else capacity
    if _in_flight >= limit:
        raise SpeechBusyError("Voice input is busy. Please try again shortly.")
    _in_flight += 1
    try:
        try:
            async with asyncio.timeout(_UPLOAD_DEADLINE_SECONDS):
                clip = await _read_clip(request, preview=preview)
            async with asyncio.timeout(_PREVIEW_DEADLINE_SECONDS if preview else None):
                text = await transcribe(clip)
        except (TimeoutError, ClientDisconnect) as exc:
            raise SpeechUnavailableError("The speech request did not finish.") from exc
    finally:
        _in_flight -= 1
    response.headers["Cache-Control"] = "private, no-store"
    logger.info("speech transcribed: preview=%s bytes=%s", preview, len(clip))
    return SpeechTranscript(text=text)
