"""Text written as it is being written: the events a slow generation —
minutes, a draft — reports while it runs, and choosing who writes it.

A generation is an async iterator of :data:`GenerationEvent`: one
:class:`Started` once everything that can refuse the request has been
checked, then :class:`TextChunk` as the text is written, and last one
:class:`Finished` with the result. :class:`TextRestarted` says the text so
far is void — a writer failed after it had started, and another writes it
again. The API layer encodes these as server-sent events
(:mod:`app.api.generation_stream`).
"""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from app.integrations.meeting.output import OutputError
from app.integrations.meeting.transport import MeetingRefused, MeetingUnavailable
from app.models.meeting_settings import MinutesSource
from app.services.meeting.context import MeetingContext, meeting_errors

T = TypeVar("T")

# Meeting failing at the task — as opposed to a signed-out session or a
# throttle, which would fail the fallback's next request just the same.
MEETING_COULD_NOT = (MeetingUnavailable, MeetingRefused, OutputError)


@dataclass(frozen=True)
class Started:
    """The request is accepted and writing begins."""


@dataclass(frozen=True)
class TextChunk:
    text: str


@dataclass(frozen=True)
class TextRestarted:
    """The text so far is void: it is being written again."""


@dataclass(frozen=True)
class Finished(Generic[T]):
    result: T


GenerationEvent = Started | TextChunk | TextRestarted | Finished[T]


async def written(
    pieces: AsyncIterator[str], finish: Callable[[str], T]
) -> AsyncIterator[GenerationEvent[T]]:
    """``pieces`` as chunks, then :class:`Finished` with ``finish`` of the
    whole text, trimmed."""
    parts: list[str] = []
    async for piece in pieces:
        parts.append(piece)
        yield TextChunk(piece)
    yield Finished(finish("".join(parts).strip()))


async def stream_by_source(
    ctx: MeetingContext,
    source: MinutesSource,
    *,
    meeting: Callable[[], AsyncIterator[GenerationEvent[T]]],
    model: Callable[[], AsyncIterator[GenerationEvent[T]]],
) -> AsyncIterator[GenerationEvent[T]]:
    """Write with whoever the settings name, falling back from Meeting to
    the model under ``auto`` — announcing the restart if Meeting had
    already written something."""
    if source != MinutesSource.SYSTEM:
        wrote = False
        async with meeting_errors(ctx):
            try:
                async for event in meeting():
                    wrote = wrote or isinstance(event, TextChunk)
                    yield event
                return
            except MEETING_COULD_NOT:
                if source == MinutesSource.MEETING:
                    raise
        if wrote:
            yield TextRestarted()
    async for event in model():
        yield event
