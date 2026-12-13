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


async def _read_clip(request: Request) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "audio/wav":
        raise SpeechAudioInvalidError("Expected 16 kHz mono PCM WAV.")
    clip = await read_capped_body(
        request,
        settings.speech_max_audio_bytes,
        too_large=SpeechAudioTooLargeError("The recording is too long."),
    )
    check_clip(clip)
    return clip


@router.post(
    "/speech/transcribe",
    dependencies=[Depends(authenticate_and_get_user)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
        },
    },
)
@limiter.limit("20/minute")
async def transcribe_speech(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> SpeechTranscript:
    """Transcribe one short recording."""
    # Auth shares this request's session. Don't hold its connection while
    # receiving the upload or waiting for the speech provider.
    await release_connection(db)
    # One event loop per worker, no await between checking and taking a slot.
    # Limit the upload as well as the provider call; don't queue audio in RAM.
    global _in_flight
    if _in_flight >= settings.speech_max_in_flight_per_worker:
        raise SpeechBusyError("Voice input is busy. Please try again shortly.")
    _in_flight += 1
    try:
        try:
            async with asyncio.timeout(_UPLOAD_DEADLINE_SECONDS):
                clip = await _read_clip(request)
        except (TimeoutError, ClientDisconnect) as exc:
            raise SpeechUnavailableError("The recording upload did not finish.") from exc
        text = await transcribe(clip)
    finally:
        _in_flight -= 1
    response.headers["Cache-Control"] = "private, no-store"
    logger.info("speech transcribed: bytes=%s", len(clip))
    return SpeechTranscript(text=text)
