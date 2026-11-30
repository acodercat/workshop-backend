"""``short_lock`` releases its key however the guarded block ends."""

import anyio

from app.services.redis import short_lock


class _Lock:
    """A lock whose release, like redis-py's, awaits — a point at which a
    cancelled scope would cancel it."""

    def __init__(self, values: dict[str, str], key: str) -> None:
        self._values = values
        self._key = key

    async def acquire(self) -> bool:
        self._values[self._key] = "held"
        return True

    async def release(self) -> None:
        await anyio.sleep(0)
        self._values.pop(self._key, None)


class _Redis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def lock(self, key: str, timeout: int, blocking: bool) -> _Lock:
        return _Lock(self.values, key)


async def test_a_holder_cancelled_mid_way_still_releases_the_lock() -> None:
    # A streamed response is cancelled when its client leaves; an unshielded
    # release would be cancelled with it and the lock stand until its TTL.
    redis = _Redis()
    with anyio.CancelScope() as scope:
        async with short_lock(redis, "minutes", ttl_seconds=60):  # type: ignore[arg-type]
            assert redis.values == {"minutes": "held"}
            scope.cancel()
            await anyio.sleep(1)

    assert redis.values == {}
