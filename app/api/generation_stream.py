"""A streamed generation as server-sent events.

The events of :mod:`app.services.meeting.generation`, one SSE event each:

- ``started`` — the request was accepted;
- ``text`` ``{"text": ...}`` — text just written;
- ``restart`` — the text so far is void, and is being written again;
- ``done`` — the result, the endpoint's response model;
- ``error`` — the error envelope, for a failure after ``started``.

A failure before ``started`` — the meeting not found, nothing to write
from, the session signed out — is an ordinary error response, so a client
handles it as it handles any request's.
"""

import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from typing import TypeVar

import sentry_sdk
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from app.errors import AppError
from app.exception_handlers import app_error_envelope, unexpected_error_envelope
from app.services.meeting.generation import (
    Finished,
    GenerationEvent,
    Started,
    TextChunk,
    TextRestarted,
)

logger = logging.getLogger(__name__)

ResultT = TypeVar("ResultT", bound=BaseModel)

# Under the proxies' idle timeouts, for a writer slow to its first word.
_PING_SECONDS = 15
# Tells nginx not to buffer this response, which would hold back the text.
_UNBUFFERED = {"X-Accel-Buffering": "no"}


async def generation_response(
    events: AsyncGenerator[GenerationEvent[ResultT], None],
) -> EventSourceResponse:
    """Stream ``events``.

    The first event is awaited here, before the response starts: the
    generation checks everything that can refuse it before ``started``,
    so those refusals raise from this call and are answered as errors —
    and the request's dependencies are still open while they run. The
    rest runs only if the response is sent, which is why a generation
    holds nothing at ``started``.
    """
    first = await anext(events)
    return EventSourceResponse(_encoded(first, events), ping=_PING_SECONDS, headers=_UNBUFFERED)


async def _encoded(
    first: GenerationEvent[ResultT],
    events: AsyncGenerator[GenerationEvent[ResultT], None],
) -> AsyncIterator[ServerSentEvent]:
    # Closed however the response ends, so a client leaving mid-way
    # releases what the generation holds.
    async with aclosing(events):
        yield _encode(first)
        try:
            async for event in events:
                yield _encode(event)
        except AppError as exc:
            yield _error(app_error_envelope(exc))
        except Exception as exc:
            logger.exception("generation failed after it started: %s", exc)
            sentry_sdk.capture_exception(exc)
            yield _error(unexpected_error_envelope())


def _encode(event: GenerationEvent[ResultT]) -> ServerSentEvent:
    match event:
        case Started():
            return ServerSentEvent(event="started", data="{}")
        case TextChunk():
            return ServerSentEvent(
                event="text", data=json.dumps({"text": event.text}, ensure_ascii=False)
            )
        case TextRestarted():
            return ServerSentEvent(event="restart", data="{}")
        case Finished():
            return ServerSentEvent(event="done", data=event.result.model_dump_json())


def _error(envelope: dict[str, object]) -> ServerSentEvent:
    return ServerSentEvent(event="error", data=json.dumps(envelope, ensure_ascii=False))
