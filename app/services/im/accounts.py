"""Connecting, claiming and disconnecting chat accounts.

An account answers one person (see :mod:`app.models.im_account`). Where
connecting says who that is, the row is written with its owner. Where it
does not, the user proves it from inside the chat: the page shows a claim
code, and the first sender to message the account with it becomes its
owner. The code lives in Redis for a few minutes and dies on use or after a
handful of wrong guesses — six digits are only as strong as the number of
tries allowed against them.

Functions here flush; the caller commits, then tells the gateway
(:func:`notify_accounts_changed`) so the account's channel follows at once.
"""

import hmac
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

import redis.asyncio as aioredis
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    ImAccountExistsError,
    ImAccountNotFoundError,
    ImAccountTakenError,
    ImConnectMethodError,
    ImCredentialInvalidError,
)
from app.integrations.im.protocol import Connected, CredentialMalformed, Platform, SecretConnect
from app.models.im_account import ImAccount, ImAccountStatus, ImChannelFault
from app.services.im.credentials import seal
from app.services.im.platforms import spec_for
from app.services.redis import IM_ACCOUNTS_CHANNEL

logger = logging.getLogger(__name__)

CLAIM_CODE_TTL_SECONDS = 600
_CLAIM_CODE_DIGITS = 6
_CLAIM_ATTEMPTS = 5


async def list_accounts(db: AsyncSession, user_id: int) -> list[ImAccount]:
    """The user's connected accounts, oldest first."""
    rows = await db.execute(
        select(ImAccount).where(ImAccount.user_id == user_id).order_by(ImAccount.id)
    )
    return list(rows.scalars().all())


async def get_account(db: AsyncSession, user_id: int, account_id: int) -> ImAccount:
    """The user's account with that id. Raises
    :class:`ImAccountNotFoundError` for anyone else's as for none."""
    account = (
        await db.execute(
            select(ImAccount).where(ImAccount.id == account_id, ImAccount.user_id == user_id)
        )
    ).scalar_one_or_none()
    if account is None:
        raise ImAccountNotFoundError("Chat account not found.")
    return account


@dataclass(frozen=True)
class ImConnection:
    """An account just connected, and the code its owner claims it with
    when connecting did not say who that is."""

    account: ImAccount
    claim_code: str | None


async def connect(
    db: AsyncSession,
    redis: aioredis.Redis,
    *,
    user_id: int,
    platform: Platform,
    connected: Connected,
) -> ImConnection:
    """Record an account the user has just connected, with a claim code if
    it has no owner yet. See :func:`connect_account` for what is refused."""
    account = await connect_account(db, user_id=user_id, platform=platform, connected=connected)
    if account.owner_external_id is not None:
        return ImConnection(account, claim_code=None)
    return ImConnection(account, claim_code=await issue_claim_code(redis, account.id))


async def connect_with_secrets(
    db: AsyncSession,
    redis: aioredis.Redis,
    *,
    user_id: int,
    platform: Platform,
    secrets_entered: Mapping[str, str],
) -> ImConnection:
    """Connect an account from the secrets the user copied from the
    platform's console.

    Raises:
        ImConnectMethodError: the platform is connected by QR code.
        ImCredentialInvalidError: the secrets cannot be a credential.
    """
    connector = spec_for(platform).connect
    if not isinstance(connector, SecretConnect):
        raise ImConnectMethodError("This platform is connected by QR code.")
    try:
        connected = connector.parse(secrets_entered)
    except CredentialMalformed as malformed:
        raise ImCredentialInvalidError(f"Not a valid {malformed}.") from None
    return await connect(db, redis, user_id=user_id, platform=platform, connected=connected)


async def connect_account(
    db: AsyncSession, *, user_id: int, platform: Platform, connected: Connected
) -> ImAccount:
    """Record an account the user has just connected.

    Connecting the account they already have on the platform replaces its
    credential — that is how one whose credential expired is brought back.
    Its cursor is dropped with the old credential: it was the old one's
    position in the feed.

    Raises:
        ImAccountTakenError: the account is connected to another user.
        ImAccountExistsError: the user has a different account on this
            platform.
    """
    holder = (
        await db.execute(
            select(ImAccount).where(
                ImAccount.platform == platform,
                ImAccount.external_account_id == connected.account_id,
            )
        )
    ).scalar_one_or_none()
    if holder is not None and holder.user_id != user_id:
        raise ImAccountTakenError("This chat account is connected to another user.")
    account = holder or await _account_on(db, user_id, platform)
    if account is None:
        account = ImAccount(
            user_id=user_id,
            platform=platform,
            external_account_id=connected.account_id,
            owner_external_id=connected.owner_id,
            encrypted_credential=seal(connected.credential),
        )
        db.add(account)
    elif account.external_account_id != connected.account_id:
        raise ImAccountExistsError("Disconnect the account on this platform first.")
    else:
        account.encrypted_credential = seal(connected.credential)
        account.receive_cursor = None
        account.status = ImAccountStatus.ACTIVE
        account.channel_fault = None
        # An owner connecting tells us replaces one claimed in the chat;
        # one it does not tell us leaves the claim standing.
        account.owner_external_id = connected.owner_id or account.owner_external_id
    await db.flush()
    return account


async def _account_on(db: AsyncSession, user_id: int, platform: Platform) -> ImAccount | None:
    return (
        await db.execute(
            select(ImAccount).where(ImAccount.user_id == user_id, ImAccount.platform == platform)
        )
    ).scalar_one_or_none()


async def disconnect_account(db: AsyncSession, redis: aioredis.Redis, account: ImAccount) -> None:
    """Forget the account: its credential, its chats, its claim code."""
    await redis.delete(_claim_key(account.id), _claim_attempts_key(account.id))
    await db.delete(account)
    await db.flush()


async def notify_accounts_changed(redis: aioredis.Redis) -> None:
    """Tell the gateway an account was connected or disconnected. After the
    commit; never raises — its periodic reconciliation catches up."""
    try:
        await redis.publish(IM_ACCOUNTS_CHANNEL, "")
    except Exception:
        logger.warning("im accounts: gateway not notified — it reconciles soon", exc_info=True)


async def require_reauthorization(db: AsyncSession, account_id: int, fault: ImChannelFault) -> None:
    """The account's credential no longer works: stop holding its channel
    until the user connects it again."""
    await db.execute(
        update(ImAccount)
        .where(ImAccount.id == account_id)
        .values(status=ImAccountStatus.REAUTH_REQUIRED, channel_fault=fault)
    )


async def record_channel_fault(
    db: AsyncSession, account_id: int, fault: ImChannelFault | None
) -> None:
    """Why the account's channel went down, or ``None`` as it is opened
    again."""
    await db.execute(
        update(ImAccount).where(ImAccount.id == account_id).values(channel_fault=fault)
    )


# ── Claiming ────────────────────────────────────────────────────────────────


def _claim_key(account_id: int) -> str:
    return f"im:claim:{account_id}"


def _claim_attempts_key(account_id: int) -> str:
    return f"im:claim_attempts:{account_id}"


async def issue_claim_code(redis: aioredis.Redis, account_id: int) -> str:
    """A fresh code for the account's owner to send it. Replaces any
    earlier one."""
    code = f"{secrets.randbelow(10**_CLAIM_CODE_DIGITS):0{_CLAIM_CODE_DIGITS}d}"
    await redis.set(_claim_key(account_id), code, ex=CLAIM_CODE_TTL_SECONDS)
    await redis.delete(_claim_attempts_key(account_id))
    return code


async def redeem_claim_code(redis: aioredis.Redis, account_id: int, text: str) -> bool:
    """Whether ``text`` is the account's live claim code. A match spends
    the code; too many misses spend it too. Only a message shaped like a
    code is a guess — a greeting sent before the code is not."""
    guess = text.strip()
    if len(guess) != _CLAIM_CODE_DIGITS or not guess.isdigit():
        return False
    stored = await redis.get(_claim_key(account_id))
    if stored is None:
        return False
    code = stored.decode() if isinstance(stored, bytes) else stored
    if hmac.compare_digest(guess.encode(), code.encode()):
        await redis.delete(_claim_key(account_id), _claim_attempts_key(account_id))
        return True
    attempts = await redis.incr(_claim_attempts_key(account_id))
    await redis.expire(_claim_attempts_key(account_id), CLAIM_CODE_TTL_SECONDS)
    if attempts >= _CLAIM_ATTEMPTS:
        await redis.delete(_claim_key(account_id), _claim_attempts_key(account_id))
    return False
