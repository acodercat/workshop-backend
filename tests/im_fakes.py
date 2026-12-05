"""Stand-ins for the IM tests: a channel that records what it was asked to
send, a sink for a pushed feed, the sliver of Redis the services use, and
waiting with a deadline."""

import asyncio
import fnmatch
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


class FakeRedis:
    """Strings, counters, publishing and locks, without expiry."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.values.pop(key, None)

    async def incr(self, key: str) -> int:
        count = int(self.values.get(key, "0")) + 1
        self.values[key] = str(count)
        return count

    async def expire(self, key: str, seconds: int) -> None:
        return None

    async def publish(self, channel: str, payload: str) -> None:
        self.published.append((channel, payload))

    async def scan_iter(self, match: str):
        for key in list(self.values):
            if fnmatch.fnmatchcase(key, match):
                yield key

    def lock(self, key: str, timeout: int | None = None, blocking: bool = True) -> "FakeLock":
        return FakeLock(self, key)


class FakeLock:
    """A Redis lock over :class:`FakeRedis`: held while its key is set."""

    def __init__(self, redis: FakeRedis, key: str) -> None:
        self._redis = redis
        self._key = key

    async def acquire(self) -> bool:
        if self._key in self._redis.values:
            return False
        self._redis.values[self._key] = "held"
        return True

    async def release(self) -> None:
        self._redis.values.pop(self._key, None)
