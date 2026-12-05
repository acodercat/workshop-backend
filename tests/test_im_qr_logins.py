"""Connecting an account by QR code: the attempt's record in Redis, and
what each poll does with it."""

import asyncio
import contextlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.errors import ImAccountTakenError, ImPlatformUnavailableError, ImQrLoginExpiredError
from app.integrations.im.protocol import (
    ChannelUnavailable,
    Connected,
    Platform,
    QrChallenge,
    QrExpired,
    QrPending,
)
from app.services.im import qr_logins
from app.services.im.platforms import PlatformNotOffered
from app.services.redis import LockHeld
from tests.redis_fakes import FakeRedis


class _Scanner:
    """A QR-connected platform whose polls answer as a test says."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.polled: list[str] = []
        self.abandoned: list[str] = []

    async def begin(self) -> QrChallenge:
        return QrChallenge(qr_content="https://scan/qr-1", handle="qr-1")

    async def abandon(self, handle: str) -> None:
        self.abandoned.append(handle)

    async def poll(self, handle: str):
        self.polled.append(handle)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


@pytest.fixture
def platform(monkeypatch):
    """The platform's connector, and ``connect`` replaced."""
    parts = SimpleNamespace(
        scanner=_Scanner(),
        connect=AsyncMock(return_value=SimpleNamespace(account=SimpleNamespace(id=5))),
        get_account=AsyncMock(return_value="account 5"),
    )
    monkeypatch.setattr(
        qr_logins, "spec_for", lambda _platform: SimpleNamespace(connect=parts.scanner)
    )
    monkeypatch.setattr(qr_logins, "connect", parts.connect)
    monkeypatch.setattr(qr_logins, "get_account", parts.get_account)
    return parts


async def _begin(redis: FakeRedis) -> str:
    login = await qr_logins.begin_qr_login(redis, 7, Platform.WEIXIN)
    assert login.qr_content == "https://scan/qr-1"
    return login.login_id


class TestBegin:
    async def test_the_attempt_is_kept_under_a_random_id(self, platform) -> None:
        redis = FakeRedis()

        login_id = await _begin(redis)

        assert len(login_id) >= 32
        stored = json.loads(redis.values[f"im:qr_login:{login_id}"])
        assert stored == {
            "user_id": 7,
            "platform": "WEIXIN",
            "handle": "qr-1",
            "account_id": None,
            "scanned": False,
        }

    async def test_a_platform_out_of_reach_is_unavailable(self, platform) -> None:
        platform.scanner.begin = AsyncMock(side_effect=ChannelUnavailable("down"))

        with pytest.raises(ImPlatformUnavailableError):
            await _begin(FakeRedis())


class TestCancel:
    async def test_an_unfinished_attempt_is_ended_and_the_platform_lets_go(self, platform) -> None:
        # A platform may hold a session for the code, and a linked device
        # once it is scanned: a closed dialog must not leave either behind.
        redis = FakeRedis()
        login_id = await _begin(redis)

        await qr_logins.cancel_qr_login(redis, 7, login_id)

        assert platform.scanner.abandoned == ["qr-1"]
        assert f"im:qr_login:{login_id}" not in redis.values

    async def test_an_attempt_that_connected_is_not_abandoned(self, platform) -> None:
        # Its handle is an account's now.
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [Connected({"token": "t"}, "bot-1", "u-1")]
        await qr_logins.poll_qr_login("db", redis, 7, login_id)

        await qr_logins.cancel_qr_login(redis, 7, login_id)

        assert platform.scanner.abandoned == []
        assert f"im:qr_login:{login_id}" in redis.values

    async def test_someone_elses_attempt_is_left_alone(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)

        await qr_logins.cancel_qr_login(redis, 8, login_id)

        assert platform.scanner.abandoned == []
        assert f"im:qr_login:{login_id}" in redis.values

    async def test_an_attempt_already_over_is_nothing_to_cancel(self, platform) -> None:
        await qr_logins.cancel_qr_login(FakeRedis(), 7, "nope")

        assert platform.scanner.abandoned == []

    async def test_an_attempt_a_poll_is_acting_on_is_left_to_it(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        redis.values[f"im:qr_login_poll:{login_id}"] = "held"

        await qr_logins.cancel_qr_login(redis, 7, login_id)

        assert platform.scanner.abandoned == []

    async def test_a_platform_that_cannot_be_told_still_ends_the_attempt(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.abandon = AsyncMock(side_effect=ChannelUnavailable("down"))

        await qr_logins.cancel_qr_login(redis, 7, login_id)

        assert f"im:qr_login:{login_id}" not in redis.values


class TestNotOffered:
    async def test_a_platform_this_deployment_does_not_offer_is_unavailable(
        self, monkeypatch
    ) -> None:
        def not_offered(platform):
            raise PlatformNotOffered(platform)

        monkeypatch.setattr(qr_logins, "spec_for", not_offered)

        with pytest.raises(ImPlatformUnavailableError):
            await qr_logins.begin_qr_login(FakeRedis(), 7, Platform.WHATSAPP)


class TestPoll:
    async def test_a_pending_attempt_stays_to_be_polled_again(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [QrPending(scanned=True)]

        assert await qr_logins.poll_qr_login(None, redis, 7, login_id) == QrPending(scanned=True)
        assert platform.scanner.polled == ["qr-1"]
        assert f"im:qr_login:{login_id}" in redis.values

    async def test_a_confirmed_attempt_connects_the_account(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        connected = Connected(credential={"token": "t"}, account_id="bot-1", owner_id="u-1")
        platform.scanner.outcomes = [connected]

        connection = await qr_logins.poll_qr_login("db", redis, 7, login_id)

        assert connection is platform.connect.return_value
        platform.connect.assert_awaited_once_with(
            "db", redis, user_id=7, platform=Platform.WEIXIN, connected=connected
        )
        # Kept, with the account it connected.
        assert json.loads(redis.values[f"im:qr_login:{login_id}"])["account_id"] == 5

    async def test_a_connected_attempt_answers_connected_again(self, platform) -> None:
        # The first answer can be lost on the way to the page; the next poll
        # must not report the login as ended.
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [Connected({"token": "t"}, "bot-1", "u-1")]
        await qr_logins.poll_qr_login("db", redis, 7, login_id)

        again = await qr_logins.poll_qr_login("db", redis, 7, login_id)

        assert again.account == "account 5"
        assert again.claim_code is None
        platform.get_account.assert_awaited_once_with("db", 7, 5)
        # The platform is not asked again, nor the account connected twice.
        assert platform.scanner.polled == ["qr-1"]
        platform.connect.assert_awaited_once()

    async def test_a_poll_that_waited_for_the_lock_sees_the_connection(
        self, platform, monkeypatch
    ) -> None:
        # The poll ahead of this one connected the account while this one
        # waited for the lock: it must not ask the platform or connect again.
        redis = FakeRedis()
        login_id = await _begin(redis)
        attempt = await qr_logins._read(redis, login_id)

        @contextlib.asynccontextmanager
        async def taken_after_the_poll_ahead(_redis, _key, *, ttl_seconds):
            await qr_logins._store(redis, login_id, replace(attempt, account_id=5))
            yield

        monkeypatch.setattr(qr_logins, "short_lock", taken_after_the_poll_ahead)

        again = await qr_logins.poll_qr_login("db", redis, 7, login_id)

        assert again.account == "account 5"
        assert platform.scanner.polled == []
        platform.connect.assert_not_awaited()

    async def test_a_scan_that_cannot_become_an_account_is_abandoned(self, platform) -> None:
        # The phone linked, and the account turned out to be another user's:
        # the platform must not keep a device linked for nobody.
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [Connected({"token": "t"}, "bot-1", "u-1")]
        platform.connect.side_effect = ImAccountTakenError("taken")

        with pytest.raises(ImAccountTakenError):
            await qr_logins.poll_qr_login("db", redis, 7, login_id)

        assert platform.scanner.abandoned == ["qr-1"]
        assert f"im:qr_login:{login_id}" not in redis.values

    async def test_an_expired_attempt_ends(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [QrExpired()]

        assert await qr_logins.poll_qr_login(None, redis, 7, login_id) == QrExpired()
        assert f"im:qr_login:{login_id}" not in redis.values
        platform.connect.assert_not_awaited()

    async def test_someone_elses_attempt_is_no_attempt(self, platform) -> None:
        # The same answer as an id that never existed, so ids are not probed.
        redis = FakeRedis()
        login_id = await _begin(redis)

        with pytest.raises(ImQrLoginExpiredError):
            await qr_logins.poll_qr_login(None, redis, 8, login_id)
        assert platform.scanner.polled == []

    async def test_an_unknown_id_is_no_attempt(self, platform) -> None:
        with pytest.raises(ImQrLoginExpiredError):
            await qr_logins.poll_qr_login(None, FakeRedis(), 7, "nope")

    async def test_a_platform_out_of_reach_leaves_the_attempt(self, platform) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [ChannelUnavailable("down")]

        with pytest.raises(ImPlatformUnavailableError):
            await qr_logins.poll_qr_login(None, redis, 7, login_id)
        assert f"im:qr_login:{login_id}" in redis.values


class TestPollBounds:
    async def test_a_platform_that_holds_the_poll_too_long_is_unavailable(
        self, platform, monkeypatch
    ) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)

        async def held(_handle):
            await asyncio.Event().wait()

        platform.scanner.poll = held
        monkeypatch.setattr(qr_logins, "_PLATFORM_POLL_SECONDS", 0.01)

        with pytest.raises(ImPlatformUnavailableError):
            await qr_logins.poll_qr_login(None, redis, 7, login_id)
        assert f"im:qr_login:{login_id}" in redis.values

    async def test_a_poll_behind_another_says_what_is_known(self, platform, monkeypatch) -> None:
        # It cannot ask the platform: it neither claims a scan that has not
        # happened nor takes back one that has.
        redis = FakeRedis()
        login_id = await _begin(redis)

        @contextlib.asynccontextmanager
        async def held(_redis, _key, *, ttl_seconds):
            raise LockHeld()
            yield

        real_lock = qr_logins.short_lock
        monkeypatch.setattr(qr_logins, "short_lock", held)
        assert await qr_logins.poll_qr_login(None, redis, 7, login_id) == QrPending(scanned=False)

        monkeypatch.setattr(qr_logins, "short_lock", real_lock)
        platform.scanner.outcomes = [QrPending(scanned=True)]
        await qr_logins.poll_qr_login(None, redis, 7, login_id)

        monkeypatch.setattr(qr_logins, "short_lock", held)
        assert await qr_logins.poll_qr_login(None, redis, 7, login_id) == QrPending(scanned=True)
        assert len(platform.scanner.polled) == 1


class TestUndoConnected:
    async def test_an_unsaved_connection_ends_the_attempt_and_leaves_the_platform_be(
        self, platform
    ) -> None:
        redis = FakeRedis()
        login_id = await _begin(redis)
        platform.scanner.outcomes = [Connected({"token": "t"}, "bot-1", "u-1")]
        await qr_logins.poll_qr_login("db", redis, 7, login_id)

        await qr_logins.undo_connected(redis, login_id)

        assert f"im:qr_login:{login_id}" not in redis.values
        # The commit may have been made after all: what the scan made may
        # be the saved account's credential.
        assert platform.scanner.abandoned == []

    async def test_an_attempt_already_gone_is_nothing_to_undo(self, platform) -> None:
        await qr_logins.undo_connected(FakeRedis(), "nope")

        assert platform.scanner.abandoned == []
