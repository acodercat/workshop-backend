"""The sliver of Redis the services use — strings, counters, publishing,
scanning, locks and transactions, without expiry — for the tests of
services that need one: IM accounts and their gateway, Composio grants."""

import fnmatch


class FakeRedis:
    """Strings, counters, publishing and locks, without expiry."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(
        self, key: str, value: str, ex: int | None = None, get: bool = False
    ) -> str | None:
        previous = self.values.get(key)
        self.values[key] = value
        return previous if get else None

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

    def pipeline(self, transaction: bool = True) -> "FakePipeline":
        return FakePipeline(self)


class FakePipeline:
    """A ``MULTI`` over :class:`FakeRedis`: commands queue, and ``execute``
    runs them back to back — nothing else runs in between in a test."""

    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._queued: list[tuple[str, tuple, dict]] = []

    async def __aenter__(self) -> "FakePipeline":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def __getattr__(self, command: str):
        def queue(*args: object, **kwargs: object) -> None:
            self._queued.append((command, args, kwargs))

        return queue

    async def execute(self) -> list:
        queued, self._queued = self._queued, []
        return [await getattr(self._redis, name)(*args, **kwargs) for name, args, kwargs in queued]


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
