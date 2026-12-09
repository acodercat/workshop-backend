"""The pure parts of recording: the WAV handed to Meeting, where the
browser is sent for live captions, which files may be uploaded, and which
failures are worth retrying and what a retry resets."""

import struct
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.errors import RecordingConflictError, RecordingMediaUnsupportedError
from app.integrations.meeting.records import RecordInvalid, read_live_stream
from app.models.meeting_recording import (
    ArchiveState,
    CaptionTarget,
    RecordingError,
    RecordingStatus,
)
from app.schemas.meeting import MediaUploadUrlRequest
from app.services.meeting import recordings
from app.services.meeting.recordings import _retryable, media_extension, upload_url
from app.workers.meeting_archiver import wav


def test_the_wav_header_describes_16khz_mono_pcm() -> None:
    pcm = b"\x01\x00" * 16_000  # one second, sent as two windows

    data = wav([pcm[:12_000], pcm[12_000:]])

    riff, size, wave, fmt, _, audio, channels, rate, byte_rate, align, bits, tag, length = (
        struct.unpack("<4sI4s4sIHHIIHH4sI", data[:44])
    )
    assert (riff, wave, fmt, tag) == (b"RIFF", b"WAVE", b"fmt ", b"data")
    assert (audio, channels, rate, byte_rate, align, bits) == (1, 1, 16_000, 32_000, 2, 16)
    assert size == len(data) - 8 and length == len(pcm)
    assert data[44:] == pcm


def test_a_stream_url_is_found_wherever_meeting_nests_it() -> None:
    stream = read_live_stream(
        {"data": {"data": {"ws_url": "https://live.example/ws?meeting_id=s1", "meeting_id": "m1"}}},
        "https://meeting.example",
    )

    # The socket's own id wins over the response's; https becomes wss.
    assert stream.meeting_id == "s1"
    assert stream.websocket_url == "wss://live.example/ws?meeting_id=s1"


def test_a_relative_stream_url_resolves_against_meeting() -> None:
    stream = read_live_stream({"ws_url": "/ws", "meeting_id": "m1"}, "https://meeting.example")

    assert stream.websocket_url == "wss://meeting.example/ws"


@pytest.mark.parametrize(
    "data",
    [
        {"ws_url": "ws://plain.example/ws", "meeting_id": "m1"},  # unencrypted
        {"ws_url": "wss://x/ws"},  # no meeting id
        {},
    ],
)
def test_an_unusable_stream_is_refused(data) -> None:
    with pytest.raises(RecordInvalid):
        read_live_stream(data, "https://meeting.example")


@pytest.mark.parametrize("name", ["deck.pptx", "notes.txt", "noext"])
def test_only_audio_and_video_are_accepted(name) -> None:
    with pytest.raises(RecordingMediaUnsupportedError):
        upload_url(MediaUploadUrlRequest(filename=name, size_bytes=1))


def test_extensions_are_case_insensitive() -> None:
    assert media_extension("Board.MP4") == ".mp4"


@pytest.mark.parametrize(
    ("status", "error", "retryable"),
    [
        (RecordingStatus.FAILED, RecordingError.SESSION_EXPIRED, True),
        (RecordingStatus.FAILED, RecordingError.SERVICE_UNAVAILABLE, True),
        # On the user's word: only they can see whether Meeting has it.
        (RecordingStatus.FAILED, RecordingError.ARCHIVE_UNKNOWN, True),
        # Final: retrying cannot help.
        (RecordingStatus.FAILED, RecordingError.NO_SPEECH, False),
        (RecordingStatus.FAILED, None, False),
        (RecordingStatus.ARCHIVING, None, False),
    ],
)
def test_only_a_failure_that_may_pass_is_retryable(status, error, retryable) -> None:
    assert _retryable(SimpleNamespace(status=status, error=error)) is retryable


def test_an_unknown_archive_keeps_its_audio() -> None:
    # Settling drops the audio of a final failure; this one may yet be retried.
    assert not RecordingError.ARCHIVE_UNKNOWN.final


async def test_retrying_an_unknown_archive_lets_it_be_filed_again(monkeypatch) -> None:
    # Left ``REQUESTED``, the archiver would fail it as unknown again unasked.
    row = SimpleNamespace(
        status=RecordingStatus.FAILED,
        error=RecordingError.ARCHIVE_UNKNOWN,
        archive_state=ArchiveState.REQUESTED,
    )
    monkeypatch.setattr(recordings, "owned", AsyncMock(return_value=row))
    session_id = uuid.uuid4()

    await recordings.retry(AsyncMock(), 1, "recording", session_id=session_id)

    assert row.status == RecordingStatus.ARCHIVING
    assert row.archive_state == ArchiveState.NOT_REQUESTED
    assert row.error is None
    assert row.identity_session_id == session_id


async def test_a_live_recording_takes_a_new_target_until_closed(monkeypatch) -> None:
    row = SimpleNamespace(status=RecordingStatus.RECORDING, target=CaptionTarget.AUTO)
    monkeypatch.setattr(recordings, "owned", AsyncMock(return_value=row))

    await recordings.set_target(AsyncMock(), 1, "recording", target=CaptionTarget.EN_US)
    assert row.target == CaptionTarget.EN_US

    row.status = RecordingStatus.ARCHIVING
    with pytest.raises(RecordingConflictError):
        await recordings.set_target(AsyncMock(), 1, "recording", target=CaptionTarget.ZH_CN)
    assert row.target == CaptionTarget.EN_US
