"""Authorizing a user's access at Composio: the one flow mailboxes and app
Connectors share.

A grant is made out of band, on the provider's consent page, so recording
one takes two requests around that visit. :func:`begin` starts it and
remembers which grant the *slot* — a mailbox, a Connector — is waiting for;
:func:`finishing`, when the user comes back, hands the grant over for the
feature to check and record. Nothing the browser brings back is trusted:
the grant is the one the slot started last, and Composio is asked whose it
is.

Two Redis keys per slot, because a finish and the changes that end an
authorization meet at different moments. The *pending* key is taken as a
finish starts, so a replayed return — a reload, a second tab — finds
nothing. The *awaited* key outlives that, and is what :func:`release` —
disconnecting, deleting — clears; a finish checks it under its row lock
just before writing (:meth:`Finishing.still_awaited`), so a grant the slot
stopped waiting for while the user was at the provider or while Composio
answered, or one a newer attempt replaced, lands nothing.

**No grant is left behind.** A grant no row names is access the user can
neither see nor end. One that will not be recorded — refused, unreadable,
superseded, beaten to its row — is revoked here; one a change put out of
use is the feature's to revoke once that change commits, so a rollback
never leaves a row naming a revoked grant.

What differs between features is passed in, not branched on here: the
auth config, the refusals in the feature's own terms (:class:`Refusals`),
and whatever the feature checks and records inside :func:`finishing`.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import redis.asyncio as aioredis

from app.errors import AppError
from app.integrations.composio.accounts import ComposioAccounts, ConnectedAccount
from app.integrations.composio.client import ComposioUnavailableError
from app.services.composio import composio_accounts

logger = logging.getLogger(__name__)

# Longer than a user takes at a consent page. A grant never finished lapses
# at Composio; one finished after this is revoked by the next attempt, or
# left for cleanup.
_PENDING_TTL_SECONDS = 600


@dataclass(frozen=True)
class Refusals:
    """How a feature tells its user that a grant was not recorded. Each is
    raised with a message for the log; the class carries what the user
    sees."""

    # Composio could not be reached, or answered for someone else.
    unavailable: type[AppError]
    # Nothing in progress, or the slot stopped waiting for it.
    expired: type[AppError]
    # The provider granted nothing: the user declined.
    incomplete: type[AppError]
    # A newer attempt replaced this one.
    superseded: type[AppError]


@dataclass(frozen=True)
class Slot:
    """What one grant is for: a mailbox, a Connector. ``key`` names it in
    Redis — unique across features — and ``owner_id`` is the Composio user
    the grant is made under."""

    key: str
    owner_id: str
    refusals: Refusals


def _pending_key(slot: Slot) -> str:
    """The grant the slot's next finish takes. One per slot: a second
    attempt replaces the first, so finishing takes the one started last —
    the one the user meant."""
    return f"composio_grant_pending:{slot.key}"


def _awaited_key(slot: Slot) -> str:
    """The grant the slot is waiting for, until it stops waiting."""
    return f"composio_grant_awaited:{slot.key}"


def _account_id(stored: object) -> str | None:
    """An account id as Redis hands it back. The client decodes responses,
    but its type stubs cannot know that and promise bytes too."""
    if stored is None:
        return None
    return stored.decode() if isinstance(stored, bytes) else str(stored)


def _accounts(slot: Slot) -> ComposioAccounts:
    accounts = composio_accounts()
    if accounts is None:
        raise slot.refusals.unavailable("Composio is not set up on this deployment")
    return accounts


async def begin(redis: aioredis.Redis, slot: Slot, *, auth_config_id: str, return_url: str) -> str:
    """Start a grant for ``slot`` through ``auth_config_id``; returns the
    consent page to send the user to. An attempt this replaces is revoked:
    finished late in another tab, it would otherwise be a grant nothing
    names.

    Raises:
        ``slot.refusals.unavailable``: Composio could not be reached.
    """
    try:
        link = await _accounts(slot).link(slot.owner_id, auth_config_id, return_url)
    except ComposioUnavailableError as error:
        raise slot.refusals.unavailable(str(error)) from error
    superseded = _account_id(
        await redis.set(_pending_key(slot), link.account_id, ex=_PENDING_TTL_SECONDS, get=True)
    )
    await redis.set(_awaited_key(slot), link.account_id, ex=_PENDING_TTL_SECONDS)
    if superseded is not None:
        await revoke(superseded)
    return link.authorization_url


@dataclass(frozen=True)
class Finishing:
    """A grant handed over by :func:`finishing`: active, and the slot's
    user's."""

    slot: Slot
    account_id: str
    account: ConnectedAccount

    async def still_awaited(self, redis: aioredis.Redis) -> None:
        """Refuse a grant the slot no longer waits for. Call it holding the
        lock on the row the grant goes to, just before writing — as late as
        possible, since the finish has waited on Composio since the pending
        key was taken, and a disconnect in that time must win.

        Raises:
            ``refusals.expired``: the slot stopped waiting — disconnected or
                deleted meanwhile.
            ``refusals.superseded``: a newer attempt replaced this one.
        """
        awaited = _account_id(await redis.get(_awaited_key(self.slot)))
        if awaited is None:
            raise self.slot.refusals.expired("No longer waiting for this authorization")
        if awaited != self.account_id:
            raise self.slot.refusals.superseded("A newer authorization replaced this one")


@asynccontextmanager
async def finishing(redis: aioredis.Redis, slot: Slot) -> AsyncIterator[Finishing]:
    """Take the grant ``slot`` started last, read it back, and hand it over
    for the feature to check and record. Whatever the block raises revokes
    the grant — a grant that will not be recorded is not kept — so a
    feature's own refusal is simply raised.

    Raises (before the block runs):
        ``refusals.expired``: no grant of the slot's is in progress.
        ``refusals.unavailable``: Composio could not be reached, or
            answered for someone else.
        ``refusals.incomplete``: the provider granted nothing.
    """
    accounts = _accounts(slot)
    account_id = _account_id(await redis.getdel(_pending_key(slot)))
    if account_id is None:
        raise slot.refusals.expired("No authorization in progress")
    try:
        account = await accounts.read(account_id)
    except ComposioUnavailableError as error:
        # The pending key is already taken: unrevoked, nothing could ever
        # find this grant again.
        await revoke(account_id)
        raise slot.refusals.unavailable(str(error)) from error
    if account.owner_id != slot.owner_id:
        # The id came from this slot's own ``begin``, so this is Composio
        # misbehaving, not the user — and the grant is not ours to revoke.
        logger.error("Composio account %s is not under %s", account_id, slot.owner_id)
        raise slot.refusals.unavailable("Composio answered for another user")
    if not account.active:
        await revoke(account_id)
        raise slot.refusals.incomplete("The provider did not grant access")
    try:
        yield Finishing(slot=slot, account_id=account_id, account=account)
    except BaseException:
        await revoke(account_id)
        raise


async def release(redis: aioredis.Redis, slot: Slot) -> str | None:
    """Stop waiting for any grant in progress for ``slot``; returns the one
    started, if any, for the caller to revoke once its change commits. A
    finish already past taking its pending key sees the awaited key gone,
    and lands nothing."""
    pending = _account_id(await redis.getdel(_pending_key(slot)))
    await redis.delete(_awaited_key(slot))
    return pending


async def revoke(account_id: str) -> None:
    """Revoke a grant no row names. Best effort: left at Composio, a grant
    reads nothing of ours — no row names it, so no turn is handed it — and
    a change already made must not turn into an error over it. Logged for
    cleanup."""
    accounts = composio_accounts()
    if accounts is None:
        return
    try:
        await accounts.revoke(account_id)
    except ComposioUnavailableError as error:
        logger.warning("Could not revoke Composio account %s: %s", account_id, error)
