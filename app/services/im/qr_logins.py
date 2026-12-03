"""Connecting an account by QR code: the attempt between showing the code
and the user confirming it in the platform's app.

The page polls while the user scans. Each poll asks the platform once
(:meth:`~app.integrations.im.protocol.QrConnect.poll`); the attempt itself
— whose it is, which platform, the adapter's handle — lives in Redis under
a random id for as long as a code can be scanned, so any API process can
answer the next poll. It is read on every poll. An expired attempt is
removed; a connected one keeps the account it connected, so a poll whose
answer was lost on the way to the page is answered "connected" again
rather than "ended".

An id that names no live attempt and one that names someone else's are
the same answer, so ids are not probed.
"""

import json
import secrets
from dataclasses import dataclass, replace

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ImConnectMethodError, ImPlatformUnavailableError, ImQrLoginExpiredError
from app.integrations.im.protocol import (
    ChannelUnavailable,
    Platform,
    QrConnect,
    QrExpired,
    QrPending,
)
from app.services.im.accounts import ImConnection, connect, get_account
from app.services.im.platforms import spec_for

# Longer than a code stays scannable: the platform decides when it expires,
# and says so on the next poll.
_ATTEMPT_TTL_SECONDS = 600


@dataclass(frozen=True)
class QrLogin:
    """An attempt just begun: its id, and what the page draws as a QR."""

    login_id: str
    qr_content: str


@dataclass(frozen=True)
class _Attempt:
    user_id: int
    platform: Platform
    handle: str
    # Set once the attempt connected an account.
    account_id: int | None


def _key(login_id: str) -> str:
    return f"im:qr_login:{login_id}"


async def begin_qr_login(redis: aioredis.Redis, user_id: int, platform: Platform) -> QrLogin:
    """Ask the platform for a QR code for the user to scan.

    Raises:
        ImConnectMethodError: the platform is connected with secrets.
        ImPlatformUnavailableError: the platform could not be reached.
    """
    connector = _qr_connect(platform)
    try:
        challenge = await connector.begin()
    except ChannelUnavailable:
        raise ImPlatformUnavailableError("The chat platform could not be reached.") from None
    login_id = secrets.token_urlsafe(24)
    await _store(redis, login_id, _Attempt(user_id, platform, challenge.handle, account_id=None))
    return QrLogin(login_id=login_id, qr_content=challenge.qr_content)


async def poll_qr_login(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, login_id: str
) -> QrPending | QrExpired | ImConnection:
    """Where the user's attempt stands. Once confirmed, the account is
    connected (flushed; the caller commits) and the attempt is over.

    Raises:
        ImQrLoginExpiredError: no live attempt of the user's has this id.
        ImPlatformUnavailableError: the platform could not be reached.
    """
    attempt = await _read(redis, login_id)
    if attempt is None or attempt.user_id != user_id:
        raise ImQrLoginExpiredError("This QR login has ended.")
    if attempt.account_id is not None:
        # Asked again after it connected: the same answer. The claim code,
        # if one was issued, went out with the first answer.
        account = await get_account(db, user_id, attempt.account_id)
        return ImConnection(account, claim_code=None)
    try:
        outcome = await _qr_connect(attempt.platform).poll(attempt.handle)
    except ChannelUnavailable:
        raise ImPlatformUnavailableError("The chat platform could not be reached.") from None
    if isinstance(outcome, QrPending):
        return outcome
    if isinstance(outcome, QrExpired):
        await redis.delete(_key(login_id))
        return outcome
    connection = await connect(
        db, redis, user_id=user_id, platform=attempt.platform, connected=outcome
    )
    await _store(redis, login_id, replace(attempt, account_id=connection.account.id))
    return connection


def _qr_connect(platform: Platform) -> QrConnect:
    connector = spec_for(platform).connect
    if not isinstance(connector, QrConnect):
        raise ImConnectMethodError("This platform is connected with secrets.")
    return connector


async def _store(redis: aioredis.Redis, login_id: str, attempt: _Attempt) -> None:
    """Write the attempt. The expiry restarts with each write: a connected
    attempt is kept as long as a new one."""
    stored = {
        "user_id": attempt.user_id,
        "platform": attempt.platform.value,
        "handle": attempt.handle,
        "account_id": attempt.account_id,
    }
    await redis.set(_key(login_id), json.dumps(stored), ex=_ATTEMPT_TTL_SECONDS)


async def _read(redis: aioredis.Redis, login_id: str) -> _Attempt | None:
    raw = await redis.get(_key(login_id))
    if raw is None:
        return None
    stored = json.loads(raw)
    return _Attempt(
        user_id=int(stored["user_id"]),
        platform=Platform(stored["platform"]),
        handle=str(stored["handle"]),
        account_id=stored.get("account_id"),
    )
