"""A user's mailboxes: connecting one, reading them, disconnecting one.

Connecting is the shared Composio flow (:mod:`app.services.composio_grants`)
with the user's mailbox on a provider as its slot. What is mail's own: the
grant must **cover the mailbox** — the consent page lets the user finish
with the mail permission unticked, leaving an active grant that reads
nothing (:class:`MailScopeMissingError`) — and a provider holds one mailbox
per user, so reconnecting replaces the grant in place and the sessions that
had the mailbox on keep it — and clears a lost grant's mark
(:func:`mark_access_lost`).

A grant a change put out of use — replaced by a reconnect, or disconnected
— is revoked through a :data:`~app.services.deferred.Defer`, once the change
has committed, so a rollback never leaves a row naming a revoked grant.
"""

from collections.abc import Iterable

import redis.asyncio as aioredis
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import release_connection, violated_constraint
from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailAuthorizationIncompleteError,
    MailConnectionSupersededError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.composio import can_read_mail, mailbox_address
from app.integrations.mail.protocol import MailProvider
from app.models.mail_account import MailAccount
from app.services import composio_grants
from app.services.composio import composio_user_id
from app.services.composio_grants import Refusals, Slot
from app.services.deferred import Defer
from app.services.mail.deployment import auth_config_id
from config import settings

# The one-mailbox-per-provider rule, which a concurrent first connection
# runs into.
_ONE_PER_PROVIDER = "uq_mail_account_user_id_provider"

_REFUSALS = Refusals(
    unavailable=MailProviderUnavailableError,
    expired=MailAuthorizationExpiredError,
    incomplete=MailAuthorizationIncompleteError,
    superseded=MailConnectionSupersededError,
)


def _slot(user_id: int, provider: MailProvider) -> Slot:
    """What a mailbox grant is for: one per user per provider, so a second
    attempt replaces the first."""
    return Slot(
        key=f"mail:{user_id}:{provider.value}",
        composio_user_id=composio_user_id(user_id),
        refusals=_REFUSALS,
    )


async def list_accounts(db: AsyncSession, user_id: int) -> list[MailAccount]:
    """The user's connected mailboxes."""
    rows = await db.execute(select(MailAccount).where(MailAccount.user_id == user_id))
    return list(rows.scalars())


async def get_account(db: AsyncSession, user_id: int, mailbox_id: int) -> MailAccount:
    """The user's mailbox ``mailbox_id``.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
    """
    account = await db.scalar(
        select(MailAccount).where(MailAccount.id == mailbox_id, MailAccount.user_id == user_id)
    )
    if account is None:
        raise MailAccountNotFoundError(f"Mailbox {mailbox_id} not found")
    return account


async def require_owned(db: AsyncSession, user_id: int, ids: list[int]) -> list[int]:
    """``ids``, deduplicated and sorted, once every one is a mailbox of the
    user's.

    Raises:
        MailAccountNotFoundError: one is not.
    """
    return sorted(await owned_providers(db, user_id, ids))


async def owned_providers(
    db: AsyncSession, user_id: int, ids: Iterable[int]
) -> dict[int, MailProvider]:
    """The provider of each of ``ids``, once every one is a mailbox of the
    user's.

    Raises:
        MailAccountNotFoundError: one is not.
    """
    wanted = set(ids)
    if not wanted:
        return {}
    rows = await db.execute(
        select(MailAccount.id, MailAccount.provider).where(
            MailAccount.id.in_(wanted), MailAccount.user_id == user_id
        )
    )
    # ``.all()`` first: a result has ``keys()`` (its column names), so
    # ``dict()`` would take it for a mapping and index it.
    owned = dict(rows.tuples().all())
    if owned.keys() != wanted:
        raise MailAccountNotFoundError("Mailbox not found")
    return owned


async def begin_connection(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, provider: MailProvider
) -> str:
    """Start connecting a mailbox; returns the consent page to send the
    user to. Releases the connection.

    Raises:
        MailProviderUnavailableError: the provider is not offered, or
            Composio could not be reached.
    """
    config_id = auth_config_id(provider)
    if config_id is None:
        raise MailProviderUnavailableError(f"Mailbox provider {provider} is not offered here")
    return_url = f"{settings.mail_authorization_return_url}?provider={provider.value}"
    # The request's connection is held since authentication; Composio
    # answers next, for as long as it takes.
    await release_connection(db)
    return await composio_grants.begin(
        redis, _slot(user_id, provider), auth_config_id=config_id, return_url=return_url
    )


async def finish_connection(
    db: AsyncSession,
    redis: aioredis.Redis,
    user_id: int,
    provider: MailProvider,
    *,
    defer: Defer,
) -> MailAccount:
    """Record the grant the user just made; returns the mailbox, committed.
    The grant it replaced is revoked through ``defer`` — after the commit.

    Raises:
        MailAuthorizationExpiredError: no grant of this user's is in
            progress, or the mailbox was disconnected meanwhile.
        MailAuthorizationIncompleteError: the provider granted nothing.
        MailScopeMissingError: the grant does not cover the mailbox.
        MailConnectionSupersededError: a newer attempt, or a concurrent
            finish, got there first.
        MailProviderUnavailableError: Composio could not be reached, or
            answered for someone else.
    """
    slot = _slot(user_id, provider)
    # Composio answers next, for as long as it takes; the row is read under
    # a lock after that.
    await release_connection(db)
    async with composio_grants.finishing(db, redis, slot) as grant:
        if not can_read_mail(provider, grant.account):
            raise MailScopeMissingError("The grant does not cover the mailbox")
        account = await db.scalar(
            select(MailAccount)
            .where(MailAccount.user_id == user_id, MailAccount.provider == provider)
            .with_for_update()
        )
        await grant.ensure_awaited()
        # Every attempt links a new account, so a row that exists names
        # another grant — the one this replaces.
        replaced = None if account is None else account.external_account_id
        if account is None:
            account = MailAccount(user_id=user_id, provider=provider)
            db.add(account)
        account.external_account_id = grant.account_id
        account.external_user_id = slot.composio_user_id
        account.address = mailbox_address(grant.account)
        account.access_lost = False
        try:
            await db.flush()
        except IntegrityError as error:
            # Nothing to lock while the row does not exist yet, so two
            # finishes can both insert; the second runs into the
            # one-per-provider rule.
            if violated_constraint(error) != _ONE_PER_PROVIDER:
                raise
            raise MailConnectionSupersededError("The mailbox was connected concurrently") from None
    await composio_grants.commit_or_revoke(db, grant)
    if replaced is not None:
        defer(composio_grants.revoke, replaced)
    return account


async def disconnect(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, mailbox_id: int, *, defer: Defer
) -> None:
    """Forget the user's mailbox ``mailbox_id``, and stop waiting for any
    reconnect in progress. Its grant, and the reconnect's, are revoked
    through ``defer`` — after the commit. Does not commit.

    The grant is read off the deleted row itself: ``DELETE`` waits on a
    finishing reconnect's row lock, so the grant revoked is the one the row
    names once that commits, not the one it replaced.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
    """
    deleted = (
        await db.execute(
            delete(MailAccount)
            .where(MailAccount.id == mailbox_id, MailAccount.user_id == user_id)
            .returning(MailAccount.provider, MailAccount.external_account_id)
        )
    ).one_or_none()
    if deleted is None:
        raise MailAccountNotFoundError(f"Mailbox {mailbox_id} not found")
    provider, held = deleted
    await composio_grants.release(redis, _slot(user_id, provider), defer=defer)
    defer(composio_grants.revoke, held)


async def mark_access_lost(db: AsyncSession, external_account_id: str) -> None:
    """Record that the provider refused the grant ``external_account_id`` as
    gone, so the page asks for the mailbox to be connected again. Fenced on
    the grant: one the user has since replaced keeps its mailbox unmarked.
    Does not commit."""
    await db.execute(
        update(MailAccount)
        .where(MailAccount.external_account_id == external_account_id)
        .values(access_lost=True)
    )
