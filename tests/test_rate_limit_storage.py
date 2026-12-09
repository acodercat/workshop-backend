"""The limiter's Redis client gives up on a Redis that stops answering.

Limits are checked on the event loop, so a call that waits forever freezes
the process. A local socket that accepts and never replies stands in for
that Redis: the counter call must fail within the timeout, which is what
hands the limiter over to its in-memory fallback.
"""

import socket
import time

import pytest
from limits.storage import storage_from_string
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.rate_limit import _STORAGE_OPTIONS


def test_a_silent_redis_fails_the_check_instead_of_hanging() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        storage = storage_from_string(f"redis://127.0.0.1:{port}", **_STORAGE_OPTIONS)

        started = time.monotonic()
        with pytest.raises(RedisTimeoutError):
            storage.incr("probe", 60)

    assert time.monotonic() - started < 2
