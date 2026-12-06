"""The IM gateway: holds every connected chat account's channel open, and
sends finished turns back on them.

One long-lived task per account. Each opens the account's channel through
its platform's adapter and runs it — arriving messages go to the account's
:class:`~app.services.im.inbox.Inbox` — until the adapter says the
connection ended, and then acts on *how* it ended:

- unavailable — reconnect, backing off;
- superseded — another connection took the account's place; wait a good
  while before taking it back, or the two would trade it forever;
- the credential no longer works — mark the account for the user to
  connect again, and stop.

Which accounts have a task is reconciled against the ``ACTIVE`` rows: on a
word from the API that an account was connected or disconnected
(``im:accounts``), and every half minute regardless. An account whose
credential was replaced gets a new task.

**One holder per account.** A platform allows one connection per account,
and this process may run on several hosts, so a task holds a Redis lease on
its account for as long as it is connected, and lets the connection go the
moment it cannot keep the lease. A host that cannot get the lease waits and
asks again — which is also how a second host takes over from one that died,
once the dead one's lease runs out. The account's state is written only
under the credential the channel was opened with (:mod:`app.services.im.accounts`),
so a channel that has been superseded cannot overwrite it.

**Replies leave on the channel that is held.** Some platforms answer on the
very connection the message came in on, so the outbox runs here, over the
channels this process holds, rather than as a worker of its own. A turn's
end wakes it (``settle:notify``); a short poll covers an announcement that
was lost and the turns ended by the backend's recovery, which announce
nothing.

Flag-gated (``im_gateway_enabled``): of the deployments sharing a database,
only the one that serves users may run it.
"""

import asyncio
import contextlib
import enum
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import redis.asyncio as aioredis
from redis.asyncio.lock import Lock
from redis.exceptions import LockError, RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.integrations.im.pieces import SentPieces
from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelError,
    ChannelSuperseded,
    ChatChannel,
    OutboundMessage,
    Recipient,
)
from app.models.im_account import ImAccount, ImAccountStatus, ImChannelFault
from app.services.im import accounts
from app.services.im.credentials import CredentialUnreadable, unseal
from app.services.im.inbox import Inbox, sweep_inbound
from app.services.im.outbox import Outbox
from app.services.im.platforms import offered_specs, spec_for
from app.services.im.sweep import sweep_platforms
from app.services.redis import IM_ACCOUNTS_CHANNEL, SETTLE_NOTIFY_CHANNEL
from app.workers.pubsub import subscribe_forever

logger = logging.getLogger(__name__)

# The longest a connected or disconnected account waits for its channel to
# follow, when the API's word about it was lost.
_RECONCILE_SECONDS = 30
# The longest a finished turn waits to be sent when its announcement was
# lost, or there was none.
_DELIVERY_SECONDS = 5
_SWEEP_SECONDS = 3600

# A lease outlives a few missed renewals, so a slow moment does not hand
# the account to another host; a dead host's is free within the minute.
_LEASE_SECONDS = 60
_LEASE_RENEW_SECONDS = 20

_RECONNECT_FLOOR_SECONDS = 2
_RECONNECT_CEILING_SECONDS = 300
# A connection that stayed up this long was a working one: the next
# failure starts the backoff over.
_STABLE_SECONDS = 60
_SUPERSEDED_WAIT_SECONDS = 600


@dataclass
class _Holder:
    """An account's task, and the credential it was started with."""

    task: asyncio.Task[None]
    sealed_credential: str


class _Gateway:
    def __init__(self, redis: aioredis.Redis) -> None:
        self._redis = redis
        self._holders: dict[int, _Holder] = {}
        # The channels that are open right now, by account id.
        self._channels: dict[int, ChatChannel] = {}
        self._outbox = Outbox()

    async def run(self) -> None:
        accounts_changed = asyncio.Event()
        turn_ended = asyncio.Event()

        async def note_accounts_changed(_payload: str) -> None:
            accounts_changed.set()

        async def note_turn_ended(_session_id: str) -> None:
            turn_ended.set()

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(
                subscribe_forever(self._redis, IM_ACCOUNTS_CHANNEL, note_accounts_changed)
            )
            tasks.create_task(
                subscribe_forever(self._redis, SETTLE_NOTIFY_CHANNEL, note_turn_ended)
            )
            tasks.create_task(self._reconcile_forever(tasks, accounts_changed))
            tasks.create_task(self._deliver_forever(turn_ended))
            tasks.create_task(_sweep_forever(self._redis))

    # ── Which accounts are held ─────────────────────────────────────────────

    async def _reconcile_forever(self, tasks: asyncio.TaskGroup, changed: asyncio.Event) -> None:
        while True:
            # Cleared before the read: a change during it is read again
            # rather than left to the gap.
            changed.clear()
            try:
                await self._reconcile(tasks, await _active_accounts())
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("im gateway: reconciliation failed")
            await _wait(changed, _RECONCILE_SECONDS)

    async def _reconcile(self, tasks: asyncio.TaskGroup, active: dict[int, str]) -> None:
        """Make the held accounts the active ones: start a task for each
        new account, stop the task of each one gone or whose credential
        changed, and restart any that ended. A stopped task is waited out
        before its account's new one starts, so the lease it held is free
        for the new one to take at once."""
        stopped = []
        for account_id, holder in list(self._holders.items()):
            if active.get(account_id) != holder.sealed_credential or holder.task.done():
                holder.task.cancel()
                stopped.append(holder.task)
                del self._holders[account_id]
        await asyncio.gather(*stopped, return_exceptions=True)
        for account_id, sealed in active.items():
            if account_id not in self._holders:
                task = tasks.create_task(self._hold(account_id, sealed))
                self._holders[account_id] = _Holder(task, sealed)

    # ── One account ─────────────────────────────────────────────────────────

    async def _hold(self, account_id: int, sealed_credential: str) -> None:
        """Keep the account's channel open until its credential stops
        working. Never raises: one account's trouble is its own.

        Faults are written only while holding the lease — see
        :meth:`_run_once`. A host that never had it, or lost it, has nothing
        to say about the account: another host may be running it fine, and
        the write — conditioned on the credential, which is the same on
        every host — would overwrite what that host wrote."""
        sent = SentPieces()
        delay = _RECONNECT_FLOOR_SECONDS
        while True:
            opened_at = time.monotonic()
            try:
                async with _lease(self._redis, account_id) as lease:
                    after = await self._run_once(account_id, sealed_credential, sent, lease)
            except asyncio.CancelledError:
                raise
            except _LeaseHeld:
                await asyncio.sleep(_RECONCILE_SECONDS)
                continue
            except _LeaseLost:
                logger.warning("im gateway: lease on account %s lost", account_id)
                after = _After.RETRY
            except RedisError as failure:
                # Only taking the lease can raise it — the channel's run
                # catches its own. Redis is down or slow: ask again,
                # backing off as for a channel that is down.
                logger.warning(
                    "im gateway: lease on account %s not taken — %s", account_id, failure
                )
                after = _After.RETRY
            if after is _After.STOP:
                return
            if after is _After.WAIT_SUPERSEDED:
                await asyncio.sleep(_SUPERSEDED_WAIT_SECONDS)
                continue
            if time.monotonic() - opened_at >= _STABLE_SECONDS:
                delay = _RECONNECT_FLOOR_SECONDS
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RECONNECT_CEILING_SECONDS)

    async def _run_once(
        self, account_id: int, sealed_credential: str, sent: SentPieces, lease: Lock
    ) -> "_After":
        """Run the channel once, under the lease, and record how it ended
        while the lease is still this host's. Raises :class:`_LeaseLost`."""
        try:
            await _until_either_ends(
                self._run_channel(account_id, sealed_credential, sent), _keep_lease(lease)
            )
        except (asyncio.CancelledError, _LeaseLost):
            raise
        except (ChannelAuthExpired, CredentialUnreadable) as failure:
            fault = (
                ImChannelFault.AUTH_EXPIRED
                if isinstance(failure, ChannelAuthExpired)
                else ImChannelFault.CREDENTIAL_UNREADABLE
            )
            logger.warning("im gateway: account %s needs reconnecting — %s", account_id, fault)
            await _write(accounts.require_reauthorization, account_id, sealed_credential, fault)
            return _After.STOP
        except ChannelSuperseded:
            logger.warning("im gateway: account %s superseded", account_id)
            await _write(
                accounts.record_channel_fault,
                account_id,
                sealed_credential,
                ImChannelFault.SUPERSEDED,
            )
            return _After.WAIT_SUPERSEDED
        except ChannelError as failure:
            logger.info("im gateway: account %s channel down — %s", account_id, failure)
        except Exception:
            logger.exception("im gateway: account %s channel failed", account_id)
        else:
            # A channel never ends on its own, so the account is gone.
            return _After.STOP
        await _write(
            accounts.record_channel_fault,
            account_id,
            sealed_credential,
            ImChannelFault.UNAVAILABLE,
        )
        return _After.RETRY

    async def _run_channel(self, account_id: int, sealed_credential: str, sent: SentPieces) -> None:
        """Open the account's channel and run it until it ends, with the
        channel available to the outbox meanwhile. ``sent`` is the account's
        record of answers delivered in part, kept across its connections."""
        async with AsyncSessionLocal() as db:
            account = await db.get(ImAccount, account_id)
            if account is None:
                return
            platform, cursor = account.platform, account.receive_cursor
            await accounts.record_channel_fault(db, account_id, sealed_credential, None)
            await db.commit()
        channel = spec_for(platform).open_channel(unseal(sealed_credential), cursor, sent)

        async def say(to: Recipient, text: str) -> None:
            await channel.send(to, OutboundMessage(idempotency_key=uuid.uuid4().hex, markdown=text))

        self._channels[account_id] = channel
        try:
            await channel.run(Inbox(account_id, sealed_credential, self._redis, say))
        finally:
            self._channels.pop(account_id, None)

    # ── Sending finished turns back ─────────────────────────────────────────

    async def _deliver_forever(self, turn_ended: asyncio.Event) -> None:
        while True:
            turn_ended.clear()
            try:
                sent = await self._outbox.deliver_due(self._channels)
                if sent:
                    logger.info("im gateway: sent %d turn(s)", sent)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("im gateway: delivery pass failed")
            await _wait(turn_ended, _DELIVERY_SECONDS)


async def run_forever(redis: aioredis.Redis) -> None:
    """Run the gateway. Cancel-safe via :class:`asyncio.CancelledError`."""
    await _Gateway(redis).run()


async def _active_accounts() -> dict[int, str]:
    """The accounts whose channel should be held, with the sealed
    credential each is to be opened with: the active ones, on the platforms
    this deployment has an adapter for. The deployments share one database,
    and an account on a platform only another offers is that one's to hold."""
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(ImAccount.id, ImAccount.encrypted_credential).where(
                ImAccount.status == ImAccountStatus.ACTIVE,
                ImAccount.platform.in_([spec.platform for spec in offered_specs()]),
            )
        )
        return {account_id: sealed for account_id, sealed in rows.all()}


async def _write(
    operation: Callable[[AsyncSession, int, str, ImChannelFault], Awaitable[None]],
    account_id: int,
    sealed_credential: str,
    fault: ImChannelFault,
) -> None:
    """Apply one of :mod:`app.services.im.accounts`' state writes in a
    transaction of its own. A failure to record is logged, not raised — the
    channel's handling must go on."""
    try:
        async with AsyncSessionLocal() as db:
            await operation(db, account_id, sealed_credential, fault)
            await db.commit()
    except Exception:
        logger.exception("im gateway: account %s state not recorded", account_id)


async def _sweep_forever(redis: aioredis.Redis) -> None:
    """Housekeeping, hourly: the record of messages taken, and what the
    platforms keep for nothing of ours any more."""
    while True:
        try:
            async with AsyncSessionLocal() as db:
                await sweep_inbound(db)
                await db.commit()
            await sweep_platforms(redis)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("im gateway: sweep failed")
        await asyncio.sleep(_SWEEP_SECONDS)


async def _wait(event: asyncio.Event, seconds: float) -> None:
    """Wait out ``seconds``, or less if ``event`` is set first."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            await event.wait()


class _After(enum.Enum):
    """What :meth:`_Gateway._hold` does once a channel has ended."""

    STOP = enum.auto()  # the account is gone, or needs the user
    RETRY = enum.auto()  # reconnect, backing off
    WAIT_SUPERSEDED = enum.auto()  # another connection took the account


class _LeaseHeld(Exception):
    """Another process holds the account."""


class _LeaseLost(Exception):
    """The account's lease could not be kept: another process may hold it
    now, so this one must let the channel go."""


@contextlib.asynccontextmanager
async def _lease(redis: aioredis.Redis, account_id: int) -> AsyncIterator[Lock]:
    """Hold the account for the block. Raises :class:`_LeaseHeld` at once
    when another process has it, and Redis's error when Redis cannot be
    asked. Keeping it is :func:`_keep_lease`'s job."""
    lock = redis.lock(f"im:lease:{account_id}", timeout=_LEASE_SECONDS, blocking=False)
    if not await lock.acquire():
        raise _LeaseHeld
    try:
        yield lock
    finally:
        # Whatever ended the block is the error that matters; a release that
        # fails only lets the lease run out on its own.
        with contextlib.suppress(Exception):
            await lock.release()


async def _keep_lease(lock: Lock) -> None:
    """Renew the lease for as long as the channel runs. Raises
    :class:`_LeaseLost` when it is gone, or when Redis has been unreachable
    for so long that it may have run out."""
    expires_at = time.monotonic() + _LEASE_SECONDS
    while True:
        await asyncio.sleep(_LEASE_RENEW_SECONDS)
        try:
            await lock.extend(_LEASE_SECONDS, replace_ttl=True)
            expires_at = time.monotonic() + _LEASE_SECONDS
        except LockError:
            raise _LeaseLost from None
        except RedisError:
            if time.monotonic() + _LEASE_RENEW_SECONDS >= expires_at:
                raise _LeaseLost from None


async def _until_either_ends(first: Awaitable[None], second: Awaitable[None]) -> None:
    """Run both until one ends, then stop the other and end as that one
    did — its exception, if it raised."""
    tasks = [asyncio.ensure_future(first), asyncio.ensure_future(second)]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    done.pop().result()
