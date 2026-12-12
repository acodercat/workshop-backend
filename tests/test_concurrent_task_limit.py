"""Per-user concurrent running-task cap (``queue_user_message``).

The cap is checked only when ``max_concurrent_running_tasks`` is set, by
``_enforce_concurrent_task_limit`` under the reservation's user-row lock. A
real two-enqueue race needs a DB (integration tier); these cover the gate
with every collaborator stubbed, and the boundary with a fake session whose
``scalar`` returns a preset running-count.

asyncio_mode = "auto" (see pyproject.toml), so no ``@pytest.mark.asyncio``.
"""

from unittest.mock import AsyncMock

import pytest

from app.errors import ConcurrentTaskLimitError
from app.services.session import enqueue
from config import settings

CAP = 10


class _CountDb:
    """Fake AsyncSession whose ``scalar`` returns a preset running-count."""

    def __init__(self, count: int) -> None:
        self._count = count

    async def scalar(self, _stmt) -> int:
        return self._count


async def test_under_cap_is_allowed() -> None:
    # cap-1 already running → this enqueue is the cap-th → allowed.
    await enqueue._enforce_concurrent_task_limit(_CountDb(CAP - 1), user_id=1, cap=CAP)


async def test_at_cap_rejects() -> None:
    # cap already running → this enqueue would be the (cap+1)-th → rejected.
    with pytest.raises(ConcurrentTaskLimitError):
        await enqueue._enforce_concurrent_task_limit(_CountDb(CAP), user_id=1, cap=CAP)


async def test_a_set_cap_is_checked_while_usage_is_not_limited(monkeypatch, run_enqueue) -> None:
    # The cap is a setting of its own: credits and the other limits can stay
    # off while it holds.
    monkeypatch.setattr(settings, "usage_limits_enabled", False)
    monkeypatch.setattr(settings, "max_concurrent_running_tasks", CAP)

    assert "_enforce_concurrent_task_limit" in await run_enqueue(AsyncMock())


async def test_no_cap_is_checked_when_unset(monkeypatch, run_enqueue) -> None:
    monkeypatch.setattr(settings, "max_concurrent_running_tasks", None)

    assert "_enforce_concurrent_task_limit" not in await run_enqueue(AsyncMock())


def test_the_refusal_names_the_cap_for_the_client() -> None:
    # Its own ``error_type`` with the cap in ``details``: the client can say
    # "at most N tasks at once" instead of a generic rate-limit message, and
    # the message carries no user id.
    exc = ConcurrentTaskLimitError(10)

    assert exc.error_type == "concurrent_task_limit"
    assert exc.status_code == 429
    assert exc.details == {"limit": 10}
