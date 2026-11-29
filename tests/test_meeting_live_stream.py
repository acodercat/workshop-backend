"""Reopening a live recording's caption stream: only while it is still
being made, and without holding the database across the Meeting call."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.errors import RecordingConflictError
from app.models.meeting_recording import RecordingKind, RecordingStatus
from app.services.meeting import recordings

_HELD_AT = datetime(2026, 11, 29, 9, 30, tzinfo=UTC)


def _row(status: RecordingStatus) -> SimpleNamespace:
    return SimpleNamespace(status=status, title="Weekly", notes="agenda", meeting_time=_HELD_AT)


def _context(order: list[str]) -> SimpleNamespace:
    async def create_streaming(_actor, **fields):
        order.append("meeting")
        return SimpleNamespace(meeting_id="m-2", websocket_url="wss://meeting/stream?m=2")

    meetings = SimpleNamespace(create_streaming=AsyncMock(side_effect=create_streaming))
    return SimpleNamespace(meetings=meetings, actor=object(), account_id="acct-1", user_id=7)


@pytest.fixture
def owned(monkeypatch):
    def arrange(row: SimpleNamespace) -> AsyncMock:
        lookup = AsyncMock(return_value=row)
        monkeypatch.setattr(recordings, "_owned", lookup)
        return lookup

    return arrange


async def test_a_recording_being_made_gets_a_fresh_stream(owned) -> None:
    lookup = owned(_row(RecordingStatus.RECORDING))
    order: list[str] = []
    db = AsyncMock()
    db.rollback.side_effect = lambda: order.append("release")
    ctx = _context(order)

    stream = await recordings.reopen_stream(ctx, db, "r")

    assert stream.meeting_id == "m-2"
    assert stream.websocket_url == "wss://meeting/stream?m=2"
    assert lookup.await_args.kwargs == {"kind": RecordingKind.LIVE}
    # Opened as the recording was: same name, notes and time.
    assert ctx.meetings.create_streaming.await_args.kwargs == {
        "creator_id": "acct-1",
        "name": "Weekly",
        "remark": "agenda",
        "time_sec": int(_HELD_AT.timestamp()),
    }
    # The connection is let go before Meeting is called.
    assert order == ["release", "meeting"]


@pytest.mark.parametrize(
    "status", [RecordingStatus.ARCHIVING, RecordingStatus.ARCHIVED, RecordingStatus.FAILED]
)
async def test_a_closed_recording_gets_no_stream(owned, status) -> None:
    owned(_row(status))
    order: list[str] = []

    with pytest.raises(RecordingConflictError):
        await recordings.reopen_stream(_context(order), AsyncMock(), "r")

    assert order == []
