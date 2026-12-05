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

A platform may hold something for an attempt — a session opened for it,
and once the code is scanned a device linked to the user's account. An
attempt that will not become an account is therefore abandoned
(:meth:`~app.integrations.im.protocol.QrConnect.abandon`): when the page
says the user walked away (:func:`cancel_qr_login`), and when the platform
confirmed the scan but the account could not be recorded.
"""

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, replace

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ImAccountNotFoundError, ImPlatformUnavailableError, ImQrLoginExpiredError
from app.integrations.im.protocol import (
    ChannelError,
    ChannelUnavailable,
    Platform,
    QrExpired,
    QrPending,
)
from app.services.im.accounts import ImConnection, connect, get_account
from app.services.im.platforms import PlatformNotOffered, spec_for
from app.services.redis import LockHeld, short_lock

logger = logging.getLogger(__name__)

# The longest a poll waits for the platform. Adapters bound their own calls,
# but a platform may take more than one (WeChat follows a redirect with a
# second long poll): bounded here, the lock below is sure to outlast it.
_PLATFORM_POLL_SECONDS = 45

# Longer than one poll can take: the platform's answer, and connecting. A
# lock that ran out mid-poll would let a second poll connect the same scan.
_POLL_LOCK_SECONDS = _PLATFORM_POLL_SECONDS + 15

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
    # Whether the platform has said the code was scanned: what a poll that
    # cannot ask right now answers.
    scanned: bool = False


def _key(login_id: str) -> str:
    return f"im:qr_login:{login_id}"


def _poll_lock(login_id: str) -> str:
    """Held by whoever is acting on the attempt: one at a time."""
    return f"im:qr_login_poll:{login_id}"


async def begin_qr_login(redis: aioredis.Redis, user_id: int, platform: Platform) -> QrLogin:
    """Ask the platform for a QR code for the user to scan.

    Raises:
        ImPlatformUnavailableError: the platform could not be reached, or
            this deployment does not offer it.
    """
    try:
        challenge = await spec_for(platform).connect.begin()
    except (ChannelUnavailable, PlatformNotOffered):
        raise ImPlatformUnavailableError("The chat platform could not be reached.") from None
    login_id = secrets.token_urlsafe(24)
    await _store(redis, login_id, _Attempt(user_id, platform, challenge.handle, account_id=None))
    return QrLogin(login_id=login_id, qr_content=challenge.qr_content)


async def cancel_qr_login(redis: aioredis.Redis, user_id: int, login_id: str) -> None:
    """The user walked away from the attempt: end it, and have the platform
    let go of what it held for it. Nothing to do for an attempt that is not
    theirs, is already over, or connected an account — and one a poll is
    acting on right now is left to that poll."""
    try:
        async with short_lock(redis, _poll_lock(login_id), ttl_seconds=_POLL_LOCK_SECONDS):
            attempt = await _read(redis, login_id)
            if attempt is None or attempt.user_id != user_id or attempt.account_id is not None:
                return
            await redis.delete(_key(login_id))
            await _abandon(attempt)
    except LockHeld:
        return


async def _abandon(attempt: _Attempt) -> None:
    """Have the platform let go of an attempt that will not become an
    account. Never raises: the attempt is over on our side either way."""
    try:
        await spec_for(attempt.platform).connect.abandon(attempt.handle)
    except (ChannelError, PlatformNotOffered):
        logger.warning(
            "im qr login: a %s attempt was not abandoned", attempt.platform, exc_info=True
        )


async def poll_qr_login(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, login_id: str
) -> QrPending | QrExpired | ImConnection:
    """Where the user's attempt stands. Once confirmed, the account is
    connected (flushed; the caller commits) and the attempt is over.

    Raises:
        ImQrLoginExpiredError: no live attempt of the user's has this id.
        ImPlatformUnavailableError: the platform could not be reached.
    """
    # One poll at a time per attempt — two tabs, or a retried request, must
    # not both connect the account the platform confirmed once. The attempt
    # is read under the lock, so a poll that waited for it sees what the one
    # before it did.
    try:
        async with short_lock(redis, _poll_lock(login_id), ttl_seconds=_POLL_LOCK_SECONDS):
            attempt = await _read(redis, login_id)
            if attempt is None or attempt.user_id != user_id:
                raise ImQrLoginExpiredError("This QR login has ended.")
            if attempt.account_id is not None:
                return await _connected_again(db, user_id, attempt.account_id)
            return await _poll(db, redis, login_id, attempt)
    except LockHeld:
        # Another poll is asking right now, and will have the answer; this
        # one says what is known so far, so the page does not go back from
        # "scanned" to "pending".
        attempt = await _read(redis, login_id)
        if attempt is None or attempt.user_id != user_id:
            raise ImQrLoginExpiredError("This QR login has ended.") from None
        return QrPending(scanned=attempt.scanned)


async def _connected_again(
    db: AsyncSession, user_id: int, account_id: int
) -> ImConnection | QrPending:
    """The answer to a poll after the attempt connected: the same answer.
    The claim code, if one was issued, went out with the first. Until the
    poll that connected commits, the account is not there to read — still
    pending, as far as this poll can tell."""
    try:
        return ImConnection(await get_account(db, user_id, account_id), claim_code=None)
    except ImAccountNotFoundError:
        return QrPending(scanned=True)


async def _poll(
    db: AsyncSession, redis: aioredis.Redis, login_id: str, attempt: _Attempt
) -> QrPending | QrExpired | ImConnection:
    try:
        async with asyncio.timeout(_PLATFORM_POLL_SECONDS):
            outcome = await spec_for(attempt.platform).connect.poll(attempt.handle)
    except (ChannelUnavailable, PlatformNotOffered, TimeoutError):
        raise ImPlatformUnavailableError("The chat platform could not be reached.") from None
    if isinstance(outcome, QrPending):
        if outcome.scanned and not attempt.scanned:
            await _store(redis, login_id, replace(attempt, scanned=True))
        return outcome
    if isinstance(outcome, QrExpired):
        await redis.delete(_key(login_id))
        return outcome
    try:
        connection = await connect(
            db, redis, user_id=attempt.user_id, platform=attempt.platform, connected=outcome
        )
    except Exception:
        # Scanned, and not to be an account (another user's, say): the
        # platform must not be left with a device linked for nobody.
        await redis.delete(_key(login_id))
        await _abandon(attempt)
        raise
    await _store(redis, login_id, replace(attempt, account_id=connection.account.id))
    return connection


async def undo_connected(redis: aioredis.Redis, login_id: str) -> None:
    """The commit of the account a poll connected failed: end the attempt,
    rather than answer "scanned" until it expires. Never raises: the caller
    is already handling the failure.

    The platform is not told to let go of the scan. A commit that failed on
    the way back may have been made, and then what the scan made is the
    saved account's credential; one that was not made is left for the
    platform's sweep (:mod:`app.services.im.sweep`)."""
    try:
        await redis.delete(_key(login_id))
    except Exception:  # noqa: BLE001 - the commit's failure is what the caller reports
        logger.warning("im qr login: an unsaved connection was not undone", exc_info=True)


async def live_handles(redis: aioredis.Redis, platform: Platform) -> set[str]:
    """The adapter handles of every attempt on ``platform`` still live —
    what a platform's sweep must leave alone."""
    handles = set()
    async for key in redis.scan_iter(match=_key("*")):
        attempt = await _read(redis, key.removeprefix(_key("")))
        if attempt is not None and attempt.platform == platform:
            handles.add(attempt.handle)
    return handles


async def _store(redis: aioredis.Redis, login_id: str, attempt: _Attempt) -> None:
    """Write the attempt. The expiry restarts with each write: a connected
    attempt is kept as long as a new one."""
    stored = {
        "user_id": attempt.user_id,
        "platform": attempt.platform.value,
        "handle": attempt.handle,
        "account_id": attempt.account_id,
        "scanned": attempt.scanned,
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
        scanned=bool(stored.get("scanned", False)),
    )
