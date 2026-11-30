"""Creating meetings at Meeting: opening a live-interpretation stream, and
filing an uploaded recording. Each answers in its own way, unlike the rest
of Meeting — the shapes below are what it answered when this was written,
with tokens replaced.

- The streaming service answers ``201`` with the new meeting itself, not
  the ``{code, data}`` envelope. Read as an envelope, it failed every live
  interpretation.
- Filing answers ``data: null``, no id. Read as unreadable, it left a filed
  meeting looking possibly unfiled.
"""

import httpx
import pytest

from app.integrations.meeting.transport import MeetingDenied, MeetingRefused
from tests.meeting_fakes import FakeMeeting, meeting_context_for

_STREAMING = "/meeting/api/v1/streaming/create_meeting"
_FILING = "/meeting/api/v1/meeting"
_CREATED = {
    "meeting_id": "2127246036302270464",
    "name": "週會",
    "creator_id": "42",
    "description": "",
    "status": "",
    "share_url": "/meeting/ws/v1/streaming/meeting/viewer?token=t&meeting_id=2127246036302270464",
    "share_token": "t",
    "ws_url": "/meeting/ws/v1/streaming/meeting/host?token=t&meeting_id=2127246036302270464",
}


class _StreamingMeeting(FakeMeeting):
    def __init__(self, answer: httpx.Response) -> None:
        super().__init__()
        self.answer = answer

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == _STREAMING:
            return self.answer
        return super().__call__(request)


async def _open(answer: httpx.Response):
    async with meeting_context_for(_StreamingMeeting(answer)) as ctx:
        return await ctx.meetings.create_streaming(
            ctx.actor, creator_id="42", name="週會", remark="", time_sec=0
        )


async def test_the_meeting_answered_bare_opens_its_stream() -> None:
    stream = await _open(httpx.Response(201, json=_CREATED))

    assert stream.meeting_id == "2127246036302270464"
    assert stream.websocket_url == (
        "wss://meeting.test/meeting/ws/v1/streaming/meeting/host"
        "?token=t&meeting_id=2127246036302270464"
    )


async def test_an_enveloped_answer_is_read_too() -> None:
    stream = await _open(httpx.Response(200, json={"code": 0, "data": _CREATED}))

    assert stream.meeting_id == "2127246036302270464"


async def test_a_refusal_is_still_a_refusal() -> None:
    with pytest.raises(MeetingRefused):
        await _open(httpx.Response(200, json={"code": 802, "msg": "no"}))


async def test_a_signed_out_session_is_still_a_denial() -> None:
    with pytest.raises(MeetingDenied):
        await _open(httpx.Response(200, json={"code": 401}))


class _FilingMeeting(FakeMeeting):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == _FILING and request.method == "POST":
            return httpx.Response(200, json={"code": 200, "msg": "SUCCESS", "data": None})
        return super().__call__(request)


async def test_an_uploaded_recording_is_filed_though_meeting_names_no_id() -> None:
    async with meeting_context_for(_FilingMeeting()) as ctx:
        meeting_id = await ctx.meetings.create_meeting(
            ctx.actor,
            name="週會",
            remark="",
            time_sec=0,
            file_key="aimeeting/audio/42/x.wav",
            file_name="x.wav",
            duration_seconds=90,
        )

    assert meeting_id is None
