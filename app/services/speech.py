"""Turn a short recording into text via HKGAI OpenSpeech.

The composer records a clip and this sends the bytes. It is not a meeting:
nothing is filed, and the only thing that comes back is ``data.result``.
"""

import asyncio
import base64
import logging
import uuid
from urllib.parse import urlsplit

import httpx

from app.errors import SpeechNotConfiguredError, SpeechUnavailableError
from config import settings

logger = logging.getLogger(__name__)

# OpenSpeech: 2 means the audio is the base64 in ``data``, not a URL.
_RESOURCE_BYTES = 2


def read_transcript(payload: object) -> str:
    """The recognized text, or ``""`` when the recording held no speech.

    A missing or refused envelope is a failure of the service, not an empty
    recording — an empty string is what it answers when it heard nothing.
    """
    if not isinstance(payload, dict):
        raise SpeechUnavailableError("Speech recognition returned an unreadable answer.")
    code = payload.get("code")
    if code not in (200, "200", 0, None):
        raise SpeechUnavailableError("Speech recognition refused the recording.")
    data = payload.get("data")
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, str):
        raise SpeechUnavailableError("Speech recognition returned an unreadable answer.")
    return result.strip()


async def transcribe(content: bytes) -> str:
    """Recognize ``content``. The caller has already bounded its size."""
    key = settings.speech_recognize_api_key.get_secret_value().strip()
    path = settings.speech_recognize_path.strip().lstrip("/")
    base_url = settings.speech_recognize_base_url.strip()
    if not key or not path or not base_url:
        raise SpeechNotConfiguredError("Speech recognition is not configured.")

    try:
        origin = urlsplit(base_url)
        if (
            origin.scheme != "https"
            or not origin.hostname
            or origin.username is not None
            or origin.path not in ("", "/")
            or origin.query
            or origin.fragment
        ):
            raise ValueError
    except ValueError:
        raise SpeechNotConfiguredError("Speech recognition requires an HTTPS origin.") from None
    url = f"{origin.scheme}://{origin.netloc}/{path}"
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
