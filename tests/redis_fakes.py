"""The sliver of Redis the services use — strings, counters, publishing,
scanning and locks, without expiry — for the tests of services that need
one: IM accounts and their gateway, mailbox connections."""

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
