"""Text written as it is being written: the events a slow generation —
minutes, a draft — reports while it runs.

A generation is an async generator of :data:`GenerationEvent`: one
:class:`Started` once everything that can refuse the request has been
checked, then :class:`TextChunk` as the text is written, and last one
:class:`Finished` with the result. :class:`TextRestarted` says the text so
far is void — a writer failed after it had started, and another writes it
again. The API layer encodes these as server-sent events
(:mod:`app.api.generation_stream`).

:class:`Started` comes before the generation holds anything — a lock, a
connection — since a client may leave before the rest is ever asked for,
and then nothing would release it.
"""

from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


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


async def text_events(
    pieces: AsyncGenerator[str, None], finish: Callable[[str], T]
) -> AsyncGenerator[GenerationEvent[T], None]:
    """The events of text written in ``pieces``: each piece as a
    :class:`TextChunk`, then :class:`Finished` with ``finish`` of the whole
    text, trimmed."""
    parts: list[str] = []
    async with aclosing(pieces):
        async for piece in pieces:
            parts.append(piece)
            yield TextChunk(piece)
    yield Finished(finish("".join(parts).strip()))
