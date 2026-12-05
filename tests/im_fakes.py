"""Stand-ins for the IM tests: a channel that records what it was asked to
send, a sink for a pushed feed, and waiting with a deadline. Redis is
:mod:`tests.redis_fakes`."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from app.integrations.im.protocol import (
    ChannelError,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    Recipient,
)

_T = TypeVar("_T")

# Long enough for anything a test waits on here; a hang fails rather than
# stalling the suite.
_DEADLINE_SECONDS = 5


async def soon(awaitable: Awaitable[_T]) -> _T:
    """``awaitable``'s result, within the deadline."""
    async with asyncio.timeout(_DEADLINE_SECONDS):
        return await awaitable


async def eventually(check: Callable[[], object]) -> None:
    """Until ``check()`` is true, within the deadline."""
    async with asyncio.timeout(_DEADLINE_SECONDS):
        while not check():
            await asyncio.sleep(0.01)


class QueueSink:
    """The sink of a platform that pushes: what arrives, queued. Such a
    platform has no feed position, so a checkpoint is a test failure."""

    def __init__(self) -> None:
        self.messages: asyncio.Queue[InboundMessage] = asyncio.Queue()

    async def receive(self, message: InboundMessage) -> None:
        self.messages.put_nowait(message)

    async def checkpoint(self, cursor: str) -> None:
        raise AssertionError("a pushed feed has no cursor")


class FakeChannel:
    """A :class:`~app.integrations.im.protocol.ChatChannel` that sends
    nowhere. ``failing_with`` makes every send raise it."""

    def __init__(self, failing_with: ChannelError | None = None) -> None:
        self.sent: list[tuple[Recipient, OutboundMessage]] = []
        self.failing_with = failing_with

    async def run(self, sink: InboundSink) -> None:
        raise NotImplementedError

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        if self.failing_with is not None:
            raise self.failing_with
        self.sent.append((to, message))
