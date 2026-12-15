"""A streamed generation as server-sent events: what each event becomes,
and where a failure is answered — as the response, or inside it."""

import json
from collections.abc import AsyncGenerator
from typing import Any

import anyio
import pytest

from app.api.generation_stream import generation_response
from app.errors import MeetingNoTranscriptError, MeetingServiceUnavailableError
from app.schemas.meeting import MinutesDraft
from app.services.generation import (
    Finished,
    GenerationEvent,
    Started,
    TextChunk,
    TextRestarted,
)


async def _sent(events: AsyncGenerator[GenerationEvent[Any], None]) -> list[tuple[str, Any]]:
    response = await generation_response(events)
    return [(event.event, json.loads(event.data)) async for event in response.body_iterator]


async def test_each_event_becomes_one_server_sent_event() -> None:
    async def events() -> AsyncGenerator[GenerationEvent[MinutesDraft], None]:
        yield Started()
        yield TextChunk("會")
        yield TextRestarted()
        yield TextChunk("會議")
        yield Finished(MinutesDraft(content="會議", language="tc"))

    assert await _sent(events()) == [
        ("started", {}),
        ("text", {"text": "會"}),
        ("restart", {}),
        ("text", {"text": "會議"}),
        ("done", {"content": "會議", "language": "tc"}),
    ]


async def test_a_refusal_before_starting_is_the_response() -> None:
    async def events() -> AsyncGenerator[GenerationEvent[MinutesDraft], None]:
        raise MeetingNoTranscriptError("No transcript.")
        yield Started()

    with pytest.raises(MeetingNoTranscriptError):
        await generation_response(events())


async def test_a_failure_after_starting_is_an_error_event() -> None:
    async def events() -> AsyncGenerator[GenerationEvent[MinutesDraft], None]:
        yield Started()
        yield TextChunk("會")
        raise MeetingServiceUnavailableError("Meeting is unavailable.")

    sent = await _sent(events())

    assert sent[-1] == (
        "error",
        {
            "status": 502,
            "error": {"type": "meeting_service_unavailable", "message": "Meeting is unavailable."},
        },
    )


async def test_an_unexpected_failure_says_nothing_of_itself() -> None:
    async def events() -> AsyncGenerator[GenerationEvent[MinutesDraft], None]:
        yield Started()
        raise RuntimeError("database password is hunter2")

    sent = await _sent(events())

    assert sent[-1] == (
        "error",
        {
            "status": 500,
            "error": {"type": "internal_server_error", "message": "An unexpected error occurred."},
        },
    )


async def test_a_response_closed_while_cancelled_still_closes_its_generation() -> None:
    # A client leaving cancels the response; closing the generation awaits
    # (a lock released, a stream closed) and must not be cancelled with it.
    closed: list[str] = []

    async def events() -> AsyncGenerator[GenerationEvent[MinutesDraft], None]:
        try:
            yield Started()
            yield TextChunk("會")
        finally:
            await anyio.sleep(0)
            closed.append("released")

    response = await generation_response(events())
    body = response.body_iterator
    with anyio.CancelScope() as scope:
        await anext(body)
        scope.cancel()
        await body.aclose()  # type: ignore[attr-defined]

    assert closed == ["released"]
