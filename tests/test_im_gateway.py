"""The IM gateway: which accounts it holds, and what it does when an
account's channel ends.

No DB, no Redis, no platform: the account's channel is a stand-in that ends
the way a test says, and waiting is replaced so a retry is immediate.
"""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from redis.exceptions import LockError, RedisError

from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelSuperseded,
    ChannelUnavailable,
    Platform,
)
from app.models.im_account import ImChannelFault
from app.services.im.credentials import CredentialUnreadable
from app.workers import im_gateway
from tests.compiled_sql import compiled_sql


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

        await gateway._reconcile(tasks, {5: "sealed"})

        assert list(gateway._holders) == [5]
        assert len(tasks.started) == 1

    async def test_an_account_already_held_is_left_alone(self) -> None:
        gateway, tasks = self._gateway()
        await gateway._reconcile(tasks, {5: "sealed"})

        await gateway._reconcile(tasks, {5: "sealed"})

        assert len(tasks.started) == 1
        assert not tasks.started[0].cancelled()

    async def test_a_disconnected_account_loses_its_task(self) -> None:
        gateway, tasks = self._gateway()
        await gateway._reconcile(tasks, {5: "sealed"})

        await gateway._reconcile(tasks, {})

        assert gateway._holders == {}
        assert tasks.started[0].cancelled()

    async def test_a_replaced_credential_restarts_the_account(self) -> None:
        # The channel that is open was opened with the old one.
        gateway, tasks = self._gateway()
        await gateway._reconcile(tasks, {5: "old"})

        await gateway._reconcile(tasks, {5: "new"})

        assert tasks.started[0].cancelled()
        assert gateway._holders[5].sealed_credential == "new"
        assert len(tasks.started) == 2

    async def test_a_replaced_credential_waits_for_the_old_task_to_let_go(self) -> None:
        # Started first, the new task would find the old one's lease still
        # held and wait half a minute for it.
        gateway, tasks = self._gateway()
        order: list[str] = []

        async def old_holder() -> None:
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)  # releasing the lease is a round trip
                order.append("released")

        gateway._holders[5] = im_gateway._Holder(asyncio.create_task(old_holder()), "old")
        await asyncio.sleep(0)
        start = tasks.create_task

        def started_after(coroutine) -> asyncio.Task:
            order.append("started")
            return start(coroutine)

        tasks.create_task = started_after

        await gateway._reconcile(tasks, {5: "new"})

        assert order == ["released", "started"]

    async def test_a_task_that_ended_is_started_again(self) -> None:
        gateway, tasks = self._gateway()
        await gateway._reconcile(tasks, {5: "sealed"})
        tasks.started[0].set_result(None)

        await gateway._reconcile(tasks, {5: "sealed"})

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

    async def write(operation, account_id, sealed, fault) -> None:
        assert sealed == "sealed"
        parts.writes.append((operation.__name__, account_id, fault))

    async def keep_forever(_lease) -> None:
        await asyncio.Event().wait()

    async def sleep(seconds) -> None:
        parts.waits.append(seconds)

    monkeypatch.setattr(im_gateway, "_lease", lambda _redis, _account_id: _Lease())
    monkeypatch.setattr(im_gateway, "_write", write)
    monkeypatch.setattr(im_gateway, "_keep_lease", keep_forever)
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

    async def test_a_fault_is_written_before_the_lease_is_let_go(
        self, holding, monkeypatch
    ) -> None:
        # Once released, another host may take the account and run it fine:
        # a fault written after that would be written over its state.
        held = [False]
        written_while_held = []

        class _Lease:
            async def __aenter__(self) -> None:
                held[0] = True

            async def __aexit__(self, *_exc) -> bool:
                held[0] = False
                return False

        async def write(operation, _account_id, _sealed, fault) -> None:
            written_while_held.append((fault, held[0]))

        monkeypatch.setattr(im_gateway, "_lease", lambda _redis, _account_id: _Lease())
        monkeypatch.setattr(im_gateway, "_write", write)

        await _hold([ChannelUnavailable("down"), ChannelSuperseded("kicked")])

        assert written_while_held == [
            (ImChannelFault.UNAVAILABLE, True),
            (ImChannelFault.SUPERSEDED, True),
        ]

    async def test_every_connection_of_an_account_shares_what_was_sent(self, holding) -> None:
        # A long answer resent after a reconnect must skip the pieces the
        # last connection delivered.
        gateway = im_gateway._Gateway(redis=None)
        gateway._run_channel = AsyncMock(side_effect=[ChannelUnavailable("down"), _Stop()])

        with contextlib.suppress(_Stop):
            await gateway._hold(5, "sealed")

        first, second = (call.args[2] for call in gateway._run_channel.await_args_list)
        assert first is second

    async def test_a_superseded_account_waits_before_taking_it_back(self, holding) -> None:
        # Reconnecting at once would trade the account with the other
        # connection forever.
        await _hold([ChannelSuperseded("kicked")])

        assert holding.writes[0] == ("record_channel_fault", 5, ImChannelFault.SUPERSEDED)
        assert holding.waits[0] == im_gateway._SUPERSEDED_WAIT_SECONDS

    async def test_an_account_gone_ends_its_task_without_a_fault(self, holding) -> None:
        # Disconnected between reconciling and opening: nothing to retry.
        gateway = im_gateway._Gateway(redis=None)
        gateway._run_channel = AsyncMock(return_value=None)

        await gateway._hold(5, "sealed")

        gateway._run_channel.assert_awaited_once()
        assert holding.writes == []
        assert holding.waits == []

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

    async def test_redis_down_when_taking_the_lease_is_retried_with_backoff(
        self, holding, monkeypatch
    ) -> None:
        # Raised out of ``_hold``, it would end the gateway's task group and
        # with it the background process, which nothing restarts.
        attempts = iter([RedisError("down"), RedisError("down"), _Stop()])

        def lease(_redis, _account_id):
            raise next(attempts)

        monkeypatch.setattr(im_gateway, "_lease", lease)
        gateway = im_gateway._Gateway(redis=None)
        gateway._run_channel = AsyncMock()

        with contextlib.suppress(_Stop):
            await gateway._hold(5, "sealed")

        gateway._run_channel.assert_not_awaited()
        assert holding.waits == [
            im_gateway._RECONNECT_FLOOR_SECONDS,
            im_gateway._RECONNECT_FLOOR_SECONDS * 2,
        ]
        assert holding.writes == []

    async def test_a_lost_lease_ends_the_channel_and_is_retried(self, holding, monkeypatch) -> None:
        # Another host may hold the account now: running on would make two
        # connections, two feeds and every answer sent twice.
        lost = iter([im_gateway._LeaseLost(), _Stop()])

        async def keep(_lease) -> None:
            raise next(lost)

        channel_cancelled = asyncio.Event()

        async def run_channel(_account_id, _sealed, _sent) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                channel_cancelled.set()

        monkeypatch.setattr(im_gateway, "_keep_lease", keep)
        gateway = im_gateway._Gateway(redis=None)
        gateway._run_channel = run_channel

        with contextlib.suppress(_Stop):
            await gateway._hold(5, "sealed")

        assert channel_cancelled.is_set()
        # The host that took the lease may have the account running fine:
        # this one has no fault to write over what that one wrote.
        assert ("record_channel_fault", 5, ImChannelFault.UNAVAILABLE) not in holding.writes
        assert holding.waits[0] == im_gateway._RECONNECT_FLOOR_SECONDS


class _RenewingLock:
    def __init__(self, *outcomes) -> None:
        self._outcomes = list(outcomes)

    async def extend(self, _seconds, replace_ttl=False) -> None:
        outcome = self._outcomes.pop(0)
        if outcome is not None:
            raise outcome


class TestKeepLease:
    @pytest.fixture(autouse=True)
    def _clock(self, monkeypatch) -> list[float]:
        now = [0.0]

        async def sleep(seconds) -> None:
            now[0] += seconds

        monkeypatch.setattr(im_gateway.asyncio, "sleep", sleep)
        monkeypatch.setattr(im_gateway.time, "monotonic", lambda: now[0])
        return now

    async def test_a_lease_taken_by_another_is_lost(self) -> None:
        with pytest.raises(im_gateway._LeaseLost):
            await im_gateway._keep_lease(_RenewingLock(None, LockError("not owned")))

    async def test_a_redis_blip_is_ridden_out(self) -> None:
        # One failed renewal leaves time on the lease: keep going.
        lock = _RenewingLock(RedisError("blip"), None, _Stop())

        with pytest.raises(_Stop):
            await im_gateway._keep_lease(lock)

    async def test_redis_gone_until_the_lease_may_have_run_out_is_lost(self) -> None:
        lock = _RenewingLock(RedisError("down"), RedisError("down"), RedisError("down"))

        with pytest.raises(im_gateway._LeaseLost):
            await im_gateway._keep_lease(lock)


async def test_until_either_ends_stops_the_other_and_ends_as_the_first() -> None:
    other_cancelled = asyncio.Event()

    async def ends() -> None:
        raise ChannelUnavailable("down")

    async def runs() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            other_cancelled.set()

    with pytest.raises(ChannelUnavailable):
        await im_gateway._until_either_ends(ends(), runs())
    assert other_cancelled.is_set()


async def test_only_accounts_on_offered_platforms_are_held(monkeypatch) -> None:
    # The deployments share one database; an account on a platform only
    # another of them has an adapter for is that one's to hold.
    statements: list = []

    class _Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def execute(self, statement):
            statements.append(statement)
            return SimpleNamespace(all=lambda: [(5, "sealed")])

    monkeypatch.setattr(im_gateway, "AsyncSessionLocal", _Db)
    monkeypatch.setattr(
        im_gateway, "offered_specs", lambda: (SimpleNamespace(platform=Platform.WEIXIN),)
    )

    assert await im_gateway._active_accounts() == {5: "sealed"}
    assert "im_account.platform IN ('WEIXIN')" in compiled_sql(statements[0])
