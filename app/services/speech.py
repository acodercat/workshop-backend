"""Turn a short recording into text via HKGAI OpenSpeech.

The composer records a clip and this sends the bytes. It is not a meeting:
nothing is filed, and the only thing that comes back is ``data.result``.
"""

import asyncio
import base64
import logging
import struct
import uuid
import wave
from io import BytesIO

import httpx

from app.errors import (
    SpeechAudioEmptyError,
    SpeechAudioInvalidError,
    SpeechNotConfiguredError,
    SpeechUnavailableError,
)
from config import settings

logger = logging.getLogger(__name__)

# OpenSpeech: 2 means the audio is the base64 in ``data``, not a URL.
_RESOURCE_BYTES = 2


def read_transcript(payload: object) -> str:
    """The recognized text, or ``""`` when the recording held no speech.

    OpenSpeech answers HTTP 200 even when it refuses (a bad key is
    ``{"code": 401}``); success is ``code`` 200, and a clip with no speech
    in it has no ``result`` at all.
    """
    if not isinstance(payload, dict):
        raise SpeechUnavailableError("Speech recognition returned an unreadable answer.")
    if payload.get("code") != 200:
        # A bad key lands here too; the log is how an operator tells it apart.
        logger.warning(
            "speech_recognize refused: code=%s msg=%s", payload.get("code"), payload.get("msg")
        )
        raise SpeechUnavailableError("Speech recognition refused the recording.")
    data = payload.get("data")
    result = (data.get("result") or "") if isinstance(data, dict) else None
    if not isinstance(result, str):
        raise SpeechUnavailableError("Speech recognition returned an unreadable answer.")
    return result.strip()


def check_clip(clip: bytes) -> None:
    """Refuse anything but a complete, non-empty 16 kHz mono PCM WAV."""
    if not clip:
        raise SpeechAudioEmptyError("The recording is empty.")
    try:
        with wave.open(BytesIO(clip), "rb") as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16_000, 1, 2):
                raise SpeechAudioInvalidError("Expected 16 kHz mono PCM WAV.")
            frames = wav.getnframes()
            if not frames:
                raise SpeechAudioEmptyError("The recording is empty.")
            if len(wav.readframes(frames)) != frames * 2:
                raise SpeechAudioInvalidError("The recording is truncated.")
    except (wave.Error, EOFError, struct.error) as exc:
        raise SpeechAudioInvalidError("Expected 16 kHz mono PCM WAV.") from exc


async def transcribe(content: bytes) -> str:
    """Recognize ``content``. The caller has already checked it."""
    url = settings.speech_recognize_url
    key = settings.speech_recognize_api_key.get_secret_value()
    if not url or not key:
        raise SpeechNotConfiguredError("Speech recognition is not configured.")

    body = {
        "request_id": str(uuid.uuid4()),
        "resource": {
            "type": _RESOURCE_BYTES,
            "data": base64.b64encode(content).decode("ascii"),
        },
    }
    timeout = settings.speech_recognize_timeout_seconds
    try:
        # HTTPX timeouts are per network operation, not a deadline for the
        # complete response. A slow upstream must not keep this request open.
        async with asyncio.timeout(timeout), httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": key,
                    "Content-Type": "application/json; charset=utf-8",
                },
                json=body,
                follow_redirects=False,
            )
    except (TimeoutError, httpx.RequestError, httpx.InvalidURL) as exc:
        logger.warning("speech_recognize unreachable: %s", type(exc).__name__)
        raise SpeechUnavailableError("Speech recognition did not answer.") from exc

    if not response.is_success:
        logger.warning("speech_recognize status %s", response.status_code)
        raise SpeechUnavailableError("Speech recognition refused the recording.")
    try:
        payload = response.json()
    except ValueError as exc:
        raise SpeechUnavailableError("Speech recognition returned an unreadable answer.") from exc
    return read_transcript(payload)
