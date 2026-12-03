"""The IM gateway: which accounts it holds, and what it does when an
account's channel ends.

No DB, no Redis, no platform: the account's channel is a stand-in that ends
the way a test says, and waiting is replaced so a retry is immediate.
"""

import asyncio
import contextlib
from unittest.mock import AsyncMock

import pytest

from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelSuperseded,
    ChannelUnavailable,
)
from app.models.im_account import ImChannelFault
from app.services.im.credentials import CredentialUnreadable
from app.workers import im_gateway


class _Tasks:
    """Stands in for the task group: what was started, never run."""

    def __init__(self) -> None:
        self.started: list[asyncio.Task] = []

    def create_task(self, coroutine) -> asyncio.Task:
        coroutine.close()
        task = asyncio.get_running_loop().create_future()
        self.started.append(task)
        return task


class TestReconcile:
    def _gateway(self) -> tuple[im_gateway._Gateway, _Tasks]:
        return im_gateway._Gateway(redis=None), _Tasks()

    async def test_a_new_account_gets_a_task(self) -> None:
        gateway, tasks = self._gateway()

        gateway._reconcile(tasks, {5: "sealed"})

        assert list(gateway._holders) == [5]
        assert len(tasks.started) == 1

    async def test_an_account_already_held_is_left_alone(self) -> None:
        gateway, tasks = self._gateway()
        gateway._reconcile(tasks, {5: "sealed"})

        gateway._reconcile(tasks, {5: "sealed"})

        assert len(tasks.started) == 1
        assert not tasks.started[0].cancelled()

    async def test_a_disconnected_account_loses_its_task(self) -> None:
        gateway, tasks = self._gateway()
        gateway._reconcile(tasks, {5: "sealed"})

        gateway._reconcile(tasks, {})

        assert gateway._holders == {}
        assert tasks.started[0].cancelled()

    async def test_a_replaced_credential_restarts_the_account(self) -> None:
        # The channel that is open was opened with the old one.
        gateway, tasks = self._gateway()
        gateway._reconcile(tasks, {5: "old"})

        gateway._reconcile(tasks, {5: "new"})

        assert tasks.started[0].cancelled()
        assert gateway._holders[5].sealed_credential == "new"
        assert len(tasks.started) == 2

    async def test_a_task_that_ended_is_started_again(self) -> None:
        gateway, tasks = self._gateway()
        gateway._reconcile(tasks, {5: "sealed"})
        tasks.started[0].set_result(None)

        gateway._reconcile(tasks, {5: "sealed"})

        assert len(tasks.started) == 2


class _Stop(BaseException):
    """Ends a ``_hold`` loop that would otherwise retry forever. Not an
    ``Exception``: the loop survives those by design."""


@pytest.fixture
def holding(monkeypatch):
    """``_hold`` with the lease free, state writes recorded, and each wait
    recorded instead of slept."""
    parts = type("Parts", (), {})()
    parts.waits = []
    parts.writes = []

    class _Lease:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *_exc) -> bool:
            return False

    async def write(operation, account_id, fault) -> None:
        parts.writes.append((operation.__name__, account_id, fault))

    async def sleep(seconds) -> None:
        parts.waits.append(seconds)

    monkeypatch.setattr(im_gateway, "_lease", lambda _redis, _account_id: _Lease())
    monkeypatch.setattr(im_gateway, "_write", write)
    monkeypatch.setattr(im_gateway.asyncio, "sleep", sleep)
    return parts


async def _hold(endings: list) -> None:
    """Run ``_hold`` over a channel that ends as each of ``endings`` says,
    then stops the loop."""
    gateway = im_gateway._Gateway(redis=None)
    gateway._run_channel = AsyncMock(side_effect=[*endings, _Stop()])
    with contextlib.suppress(_Stop):
        await gateway._hold(5, "sealed")


class TestHold:
    async def test_an_expired_credential_stops_the_account(self, holding) -> None:
        await _hold([ChannelAuthExpired("-14")])

        # Only the user connecting it again can fix this: no retry.
        assert holding.writes == [("require_reauthorization", 5, ImChannelFault.AUTH_EXPIRED)]
        assert holding.waits == []

    async def test_a_credential_that_will_not_open_stops_the_account(self, holding) -> None:
        await _hold([CredentialUnreadable()])

        assert holding.writes == [
            ("require_reauthorization", 5, ImChannelFault.CREDENTIAL_UNREADABLE)
        ]

    async def test_an_unavailable_platform_is_retried_with_backoff(self, holding) -> None:
        await _hold([ChannelUnavailable("down"), ChannelUnavailable("down")])

        assert holding.writes[:2] == [("record_channel_fault", 5, ImChannelFault.UNAVAILABLE)] * 2
        assert holding.waits[:2] == [2, 4]

    async def test_a_superseded_account_waits_before_taking_it_back(self, holding) -> None:
        # Reconnecting at once would trade the account with the other
        # connection forever.
        await _hold([ChannelSuperseded("kicked")])

        assert holding.writes[0] == ("record_channel_fault", 5, ImChannelFault.SUPERSEDED)
        assert holding.waits[0] == im_gateway._SUPERSEDED_WAIT_SECONDS

    async def test_an_unexpected_failure_is_one_accounts_trouble(self, holding) -> None:
        await _hold([RuntimeError("adapter bug")])

        assert holding.writes[0] == ("record_channel_fault", 5, ImChannelFault.UNAVAILABLE)

    async def test_an_account_another_host_holds_is_asked_for_again_later(
        self, holding, monkeypatch
    ) -> None:
        attempts = iter([im_gateway._LeaseHeld(), _Stop()])

        def lease(_redis, _account_id):
            raise next(attempts)

        monkeypatch.setattr(im_gateway, "_lease", lease)
        gateway = im_gateway._Gateway(redis=None)
        gateway._run_channel = AsyncMock()

        with contextlib.suppress(_Stop):
            await gateway._hold(5, "sealed")

        gateway._run_channel.assert_not_awaited()
        assert holding.waits[0] == im_gateway._RECONCILE_SECONDS
        assert holding.writes[:1] != [("record_channel_fault", 5, ImChannelFault.UNAVAILABLE)]
