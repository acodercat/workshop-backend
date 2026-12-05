"""Having each platform let go of what it keeps for nothing of ours: what
it is told is still named, and when it is not asked at all."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet

from app.integrations.im.protocol import ChannelUnavailable, Platform
from app.services.im import credentials, qr_logins, sweep
from tests.redis_fakes import FakeRedis


@pytest.fixture(autouse=True)
def _key(monkeypatch) -> None:
    monkeypatch.setattr(
        credentials.settings, "im_credential_encryption_key", Fernet.generate_key().decode()
    )


def _reading(monkeypatch, *sealed: str) -> None:
    """The database holds accounts with these sealed credentials."""
    db = MagicMock(execute=AsyncMock(return_value=SimpleNamespace(scalars=lambda: sealed)))
    session = MagicMock(
        __aenter__=AsyncMock(return_value=db), __aexit__=AsyncMock(return_value=None)
    )
    monkeypatch.setattr(sweep, "AsyncSessionLocal", lambda: session)


def _offering(monkeypatch, *specs) -> None:
    monkeypatch.setattr(sweep, "offered_specs", lambda: specs)


async def _attempt(redis: FakeRedis, login_id: str, platform: Platform, handle: str) -> None:
    await qr_logins._store(redis, login_id, qr_logins._Attempt(7, platform, handle, None))


async def test_a_platform_is_told_its_accounts_and_its_live_attempts(monkeypatch) -> None:
    told = AsyncMock()
    _offering(monkeypatch, SimpleNamespace(platform=Platform.WHATSAPP, sweep=told))
    redis = FakeRedis()
    await _attempt(redis, "L1", Platform.WHATSAPP, "handle-1")
    await _attempt(redis, "L2", Platform.WEIXIN, "handle-2")  # another platform's

    _reading(monkeypatch, credentials.seal({"session": "s-1"}))

    await sweep.sweep_platforms(redis)

    told.assert_awaited_once_with([{"session": "s-1"}], {"handle-1"})


async def test_a_credential_that_will_not_open_stops_the_sweep(monkeypatch) -> None:
    # What it names is unknown: sweeping anyway could unlink a live
    # account's device.
    told = AsyncMock()
    _offering(monkeypatch, SimpleNamespace(platform=Platform.WHATSAPP, sweep=told))

    _reading(monkeypatch, credentials.seal({"session": "s-1"}), "not-sealed")

    await sweep.sweep_platforms(FakeRedis())

    told.assert_not_awaited()


async def test_one_platforms_trouble_is_its_own(monkeypatch) -> None:
    failing = AsyncMock(side_effect=ChannelUnavailable("down"))
    other = AsyncMock()
    _offering(
        monkeypatch,
        SimpleNamespace(platform=Platform.WHATSAPP, sweep=failing),
        SimpleNamespace(platform=Platform.WECOM, sweep=None),
        SimpleNamespace(platform=Platform.WEIXIN, sweep=other),
    )

    _reading(monkeypatch)

    await sweep.sweep_platforms(FakeRedis())

    other.assert_awaited_once()
