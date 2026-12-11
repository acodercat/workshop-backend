"""An upload URL asked for a file over the cap is refused as
``file_too_large`` with both sizes, which the client puts into its sentence
— not as the bare validation error a schema bound used to give it.

Library and project files are uploaded through this same URL; a meeting
recording's URL is minted by the same ``generate_upload_url``.
"""

import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_db
from app.api.public import session as session_api
from app.auth import authenticate_and_get_user
from app.exception_handlers import install_error_handlers
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.meeting import MediaRegistration, MediaUploadUrlRequest
from app.services import file_storage
from app.services.meeting.recordings import register_upload, upload_url
from config import settings


@pytest.fixture(autouse=True)
def _no_rate_limit(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)


def test_an_attachment_over_the_cap_is_too_large(monkeypatch):
    monkeypatch.setattr(session_api, "assert_upload_quota", AsyncMock())
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(session_api.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(id=7)
    size = settings.max_file_bytes + 1

    response = TestClient(app).post(
        "/sessions/upload-url", json={"filename": "big.zip", "size_bytes": size}
    )

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["type"] == "file_too_large"
    assert error["details"] == {"size_bytes": size, "max_bytes": settings.max_file_bytes}


@pytest.mark.parametrize(
    ("filename", "cap"),
    [
        ("talk.mp3", settings.meeting_max_audio_bytes),
        ("talk.M4A", settings.meeting_max_audio_bytes),
        ("talk.mp4", settings.meeting_max_video_bytes),
        ("talk.mov", settings.meeting_max_video_bytes),
    ],
)
def test_a_recording_is_held_to_its_kinds_cap(filename, cap):
    upload_url(MediaUploadUrlRequest(filename=filename, size_bytes=cap))

    with pytest.raises(file_storage.FileTooLargeError) as refused:
        upload_url(MediaUploadUrlRequest(filename=filename, size_bytes=cap + 1))

    assert refused.value.details == {"size_bytes": cap + 1, "max_bytes": cap}


async def test_a_video_over_its_cap_is_refused_at_registration(monkeypatch):
    # Under the bucket policy's cap (the audio one) but over the video one:
    # the size read back from storage decides, not the size the URL was
    # minted for.
    size = settings.meeting_max_video_bytes + 1
    monkeypatch.setattr(file_storage, "confirmed_sizes", AsyncMock(return_value=[size]))
    clear = AsyncMock()
    monkeypatch.setattr(file_storage, "clear_orphan_tags", clear)
    body = MediaRegistration(
        file_key=f"{file_storage.MEETING_MEDIA_POLICY.key_prefix}/x/talk.mp4",
        filename="talk.mp4",
        title="Talk",
        duration_seconds=60,
    )

    with pytest.raises(file_storage.FileTooLargeError):
        await register_upload(AsyncMock(), 7, body, session_id=uuid.uuid4())

    clear.assert_not_called()
