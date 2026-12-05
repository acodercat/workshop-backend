"""Connecting, claiming and disconnecting chat accounts.

An account answers one person (see :mod:`app.models.im_account`). Where
connecting says who that is, the row is written with its owner. Where it
does not, the user proves it from inside the chat: the page shows a claim
code, and the first sender to message the account with it becomes its
owner. The code lives in Redis for a few minutes and dies on use or after a
handful of wrong guesses — six digits are only as strong as the number of
tries allowed against them.

Functions here flush; the caller commits, then tells the gateway
(:func:`notify_accounts_changed`) so the account's channel follows at once,
and lets the platform go of any credential the change left unused
(:func:`release`).
"""

import hmac
import logging
import secrets
from dataclasses import dataclass

import redis.asyncio as aioredis
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ImAccountNotFoundError, ImAccountTakenError
from app.integrations.im.protocol import Connected, Platform
from app.models.im_account import ImAccount, ImAccountStatus, ImChannelFault
from app.services.im.credentials import seal, unseal
from app.services.im.platforms import spec_for
from app.services.redis import IM_ACCOUNTS_CHANNEL

logger = logging.getLogger(__name__)

# One account answers one user: the violation of this, when two users
# connect the same account at once, is the same refusal as the read's. Read
# from the message — the driver's own field is not exposed through the
# async adapter — which fails toward the generic conflict.
_ACCOUNT_CONSTRAINT = "uq_im_account_platform_account"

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
class StaleCredential:
    """A credential no account uses any more — its account was disconnected
    or connected anew — which its platform may still hold something for."""

    platform: Platform
    sealed_credential: str


@dataclass(frozen=True)
class ImConnection:
    """An account just connected: the code its owner claims it with when
    connecting did not say who that is, and the credential the connection
    put out of use, if it replaced one."""

    account: ImAccount
    claim_code: str | None
    replaced: StaleCredential | None = None


async def connect(
    db: AsyncSession,
    redis: aioredis.Redis,
    *,
    user_id: int,
    platform: Platform,
    connected: Connected,
) -> ImConnection:
    """Record an account the user has just connected, with a claim code if
    it has no owner yet.

    A user has one account per platform, so connecting another replaces the
    one they had there, with its chats — that is how an account whose
    credential expired is brought back when connecting again makes a new one
    (a WeCom scan creates a new bot). Connecting the same account again
    replaces only its credential. Either way the cursor goes with the old
    credential: it was the old one's position in the feed.

    Raises:
        ImAccountTakenError: the account is connected to another user.
    """
    account, replaced = await _connect_account(
        db, redis, user_id=user_id, platform=platform, connected=connected
    )
    claim_code = (
        None if account.owner_external_id is not None else await issue_claim_code(redis, account.id)
    )
    return ImConnection(account, claim_code=claim_code, replaced=replaced)


async def _connect_account(
    db: AsyncSession,
    redis: aioredis.Redis,
    *,
    user_id: int,
    platform: Platform,
    connected: Connected,
) -> tuple[ImAccount, StaleCredential | None]:
    """The account as now connected, and the credential that put out of
    use: the one of the account it replaced, or its own before."""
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
    replaced: StaleCredential | None
    if holder is not None:
        replaced = _renew_credential(holder, connected)
        account = holder
    else:
        previous = await _account_on(db, user_id, platform)
        replaced = await _forget(db, redis, previous) if previous is not None else None
        account = _new_account(user_id, platform, connected)
        db.add(account)
    await _flush_connected(db)
    return account, replaced


def _new_account(user_id: int, platform: Platform, connected: Connected) -> ImAccount:
    return ImAccount(
        user_id=user_id,
        platform=platform,
        external_account_id=connected.account_id,
        owner_external_id=connected.owner_id,
        encrypted_credential=seal(connected.credential),
    )


def _renew_credential(account: ImAccount, connected: Connected) -> StaleCredential:
    """The same account connected again: a new credential, and a fresh
    start in the feed. Returns the credential it replaced."""
    replaced = StaleCredential(account.platform, account.encrypted_credential)
    account.encrypted_credential = seal(connected.credential)
    account.receive_cursor = None
    account.status = ImAccountStatus.ACTIVE
    account.channel_fault = None
    # An owner connecting tells us replaces one claimed in the chat; one it
    # does not tell us leaves the claim standing.
    account.owner_external_id = connected.owner_id or account.owner_external_id
    return replaced


async def _flush_connected(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        # Another user connected the account between the read and this
        # write. Any other violation stays the generic conflict.
        if _ACCOUNT_CONSTRAINT in str(exc.orig):
            raise ImAccountTakenError("This chat account is connected to another user.") from None
        raise


async def _account_on(db: AsyncSession, user_id: int, platform: Platform) -> ImAccount | None:
    return (
        await db.execute(
            select(ImAccount).where(ImAccount.user_id == user_id, ImAccount.platform == platform)
        )
    ).scalar_one_or_none()


async def disconnect_account(
    db: AsyncSession, redis: aioredis.Redis, account: ImAccount
) -> StaleCredential:
    """Forget the account: its credential, its chats, its claim code.
    Returns the credential, for the platform to be let go of."""
    return await _forget(db, redis, account)


async def _forget(db: AsyncSession, redis: aioredis.Redis, account: ImAccount) -> StaleCredential:
    stale = StaleCredential(account.platform, account.encrypted_credential)
    await redis.delete(_claim_key(account.id), _claim_attempts_key(account.id))
    await db.delete(account)
    await db.flush()
    return stale


async def release(stale: StaleCredential | None) -> None:
    """Have the platform give up what it holds for a credential no account
    uses any more. After the commit, and never raising: the account is gone
    on our side either way, so a platform that cannot be told, or a
    credential that will not open, or a platform this deployment no longer
    offers, is left with a log line."""
    if stale is None:
        return
    try:
        await spec_for(stale.platform).release(unseal(stale.sealed_credential))
    except Exception:  # noqa: BLE001 - after the commit: any failure is only logged
        logger.warning(
            "im accounts: a %s credential was not released", stale.platform, exc_info=True
        )


async def notify_accounts_changed(redis: aioredis.Redis) -> None:
    """Tell the gateway an account was connected or disconnected. After the
    commit; never raises — its periodic reconciliation catches up."""
    try:
        await redis.publish(IM_ACCOUNTS_CHANNEL, "")
    except Exception:
        logger.warning("im accounts: gateway not notified — it reconciles soon", exc_info=True)


# The gateway's writes below name the credential the channel was opened
# with, and change nothing once it has been replaced: what a superseded
# channel saw is not the account's state any more.


async def require_reauthorization(
    db: AsyncSession, account_id: int, sealed_credential: str, fault: ImChannelFault
) -> None:
    """The account's credential no longer works: stop holding its channel
    until the user connects it again."""
    await db.execute(
        update(ImAccount)
        .where(ImAccount.id == account_id, ImAccount.encrypted_credential == sealed_credential)
        .values(status=ImAccountStatus.REAUTH_REQUIRED, channel_fault=fault)
    )


async def record_channel_fault(
    db: AsyncSession, account_id: int, sealed_credential: str, fault: ImChannelFault | None
) -> None:
    """Why the account's channel went down, or ``None`` as it is opened
    again."""
    await db.execute(
        update(ImAccount)
        .where(ImAccount.id == account_id, ImAccount.encrypted_credential == sealed_credential)
        .values(channel_fault=fault)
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
