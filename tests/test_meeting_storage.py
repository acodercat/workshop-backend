"""Putting a recording into Meeting's bucket."""

import os
from typing import Any

import pytest

from app.integrations.meeting import storage
from app.integrations.meeting.storage import UploadTicket, put_object
from app.integrations.meeting.transport import MeetingUnavailable

_TICKET = UploadTicket(
    server="https://obs.example.com",
    bucket="contents",
    key_prefix="aimeeting/audio/42/",
    access_key="ak",
    secret_key="sk",
    security_token="token",
)


class _Response:
    def __init__(self, status: int) -> None:
        self.status = status


def _client(monkeypatch, status: int) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    class Client:
        def __init__(self, **options: Any) -> None:
            seen["options"] = options

        def putContent(self, bucket: str, key: str, content: bytes) -> _Response:
            seen["put"] = (bucket, key, content)
            return _Response(status)

        def close(self) -> None:
            seen["closed"] = True

    monkeypatch.setattr(storage, "ObsClient", Client)
    return seen


async def test_certificates_are_checked_against_a_real_ca_bundle(monkeypatch) -> None:
    # Given ``ssl_verify=True`` the SDK demands a certificate but loads no
    # roots, so every upload to Meeting's bucket failed verification.
    seen = _client(monkeypatch, 200)

    await put_object(_TICKET, b"audio", extension=".wav")

    assert os.path.isfile(seen["options"]["ssl_verify"])
    assert seen["options"]["max_redirect_count"] == 0


async def test_the_key_is_the_content_under_the_tickets_prefix(monkeypatch) -> None:
    seen = _client(monkeypatch, 200)

    key = await put_object(_TICKET, b"audio", extension=".wav")

    # Content-addressed, so a retry overwrites rather than duplicates.
    assert key == "aimeeting/audio/42/a5ca0b5894324f8bb54bb9fffad29d1e.wav"
    assert seen["put"] == ("contents", key, b"audio")
    assert seen["closed"]


async def test_a_refused_upload_is_meeting_unavailable(monkeypatch) -> None:
    seen = _client(monkeypatch, 403)

    with pytest.raises(MeetingUnavailable):
        await put_object(_TICKET, b"audio", extension=".wav")
    assert seen["closed"]
