"""A user's mailboxes: connecting one, reading them, disconnecting one.

Connecting takes two requests around a visit to the provider's consent page.
:func:`begin_connection` asks the authorizer for a grant and remembers, in
Redis, which grant this user is making on this provider; :func:`finish_connection`,
called when the user comes back, reads that grant back and records it.

Nothing the user's browser brings back is trusted: the grant to finish is
the one this user started last, looked up by user and provider, and the
authorizer is asked who it belongs to and what it covers. Two refusals are
the user's to fix at the provider — they declined (:class:`MailAuthorizationIncompleteError`),
or finished with the mail permission unticked (:class:`MailScopeMissingError`) —
and in both the half-made grant is withdrawn rather than left behind.

A provider holds one mailbox per user. Reconnecting replaces the grant in
place, so the sessions that had the mailbox on keep it; the old grant is
returned to the caller to withdraw once the change has committed.
"""

import logging

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailAuthorizationIncompleteError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.protocol import MailAuthorizer, MailAuthorizerError, MailProvider
from app.models.mail_account import MailAccount
from app.services.mail.authorizer import mail_authorizer
from config import settings

logger = logging.getLogger(__name__)

# Longer than a user takes at a consent page; the grant itself expires at
# the authorizer on its own schedule.
_PENDING_TTL_SECONDS = 600


def _pending_key(user_id: int, provider: MailProvider) -> str:
    """The grant this user is making on this provider. One per pair: a
    second attempt replaces the first, so finishing always takes the one
    they started last — the one they meant."""
    return f"mail_authorization:{user_id}:{provider.value}"


def external_user_id(user_id: int) -> str:
    """The name a user's grants are made under at the authorizer."""
    return f"hkgai-office:{user_id}"


def _authorizer_for(provider: MailProvider) -> MailAuthorizer:
    authorizer = mail_authorizer()
    if authorizer is None or not authorizer.offers(provider):
        raise MailProviderUnavailableError(f"Mailbox provider {provider} is not offered here")
    return authorizer


async def list_accounts(db: AsyncSession, user_id: int) -> list[MailAccount]:
    """The user's connected mailboxes."""
    rows = await db.execute(select(MailAccount).where(MailAccount.user_id == user_id))
    return list(rows.scalars())


async def get_account(db: AsyncSession, user_id: int, account_id: int) -> MailAccount:
    """The user's mailbox ``account_id``.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
    """
    account = await db.scalar(
        select(MailAccount).where(MailAccount.id == account_id, MailAccount.user_id == user_id)
    )
    if account is None:
        raise MailAccountNotFoundError(f"Mailbox {account_id} not found")
    return account


async def require_owned(db: AsyncSession, user_id: int, ids: list[int]) -> list[int]:
    """``ids``, deduplicated, once every one is a mailbox of the user's.

    Raises:
        MailAccountNotFoundError: one is not.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return []
    owned = set(
        (
            await db.execute(
                select(MailAccount.id).where(
                    MailAccount.id.in_(wanted), MailAccount.user_id == user_id
                )
            )
        ).scalars()
    )
    if owned != set(wanted):
        raise MailAccountNotFoundError("Mailbox not found")
    return wanted


async def begin_connection(redis: aioredis.Redis, user_id: int, provider: MailProvider) -> str:
    """Start connecting a mailbox; returns the consent page to send the
    user to.

    Raises:
        MailProviderUnavailableError: the provider is not offered, or the
            authorizer could not be reached.
    """
    authorizer = _authorizer_for(provider)
    return_url = f"{settings.mail_authorization_return_url}?provider={provider.value}"
    try:
        grant = await authorizer.begin(external_user_id(user_id), provider, return_url)
    except MailAuthorizerError as error:
        raise MailProviderUnavailableError(str(error)) from error
    await redis.set(_pending_key(user_id, provider), grant.access_id, ex=_PENDING_TTL_SECONDS)
    return grant.authorization_url


async def finish_connection(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, provider: MailProvider
) -> tuple[MailAccount, str | None]:
    """Record the grant the user just made. Returns the mailbox and the
    grant it replaced, for the caller to withdraw once this has committed.

    Does not commit.

    Raises:
        MailAuthorizationExpiredError: no grant of this user's is in progress.
        MailAuthorizationIncompleteError: the provider granted nothing.
        MailScopeMissingError: the grant does not cover the mailbox.
        MailProviderUnavailableError: the authorizer could not be reached.
    """
    authorizer = _authorizer_for(provider)
    access_id = await redis.getdel(_pending_key(user_id, provider))
    if access_id is None:
        raise MailAuthorizationExpiredError("No mailbox connection in progress")
    access_id = access_id.decode() if isinstance(access_id, bytes) else str(access_id)
    try:
        access = await authorizer.read(access_id)
    except MailAuthorizerError as error:
        raise MailProviderUnavailableError(str(error)) from error

    owner = external_user_id(user_id)
    if access.owner_id != owner or not access.active:
        await _withdraw(authorizer, access_id)
        raise MailAuthorizationIncompleteError("The provider did not grant access")
    if not access.can_read_mail:
        await _withdraw(authorizer, access_id)
        raise MailScopeMissingError("The grant does not cover the mailbox")

    account = await db.scalar(
        select(MailAccount)
        .where(MailAccount.user_id == user_id, MailAccount.provider == provider)
        .with_for_update()
    )
    replaced: str | None = None
    if account is None:
        account = MailAccount(
            user_id=user_id,
            provider=provider,
            external_account_id=access_id,
            external_user_id=owner,
            address=access.address,
        )
        db.add(account)
    else:
        if account.external_account_id != access_id:
            replaced = account.external_account_id
        account.external_account_id = access_id
        account.external_user_id = owner
        account.address = access.address
    await db.flush()
    return account, replaced


async def disconnect(db: AsyncSession, account: MailAccount) -> str:
    """Forget the mailbox; returns its grant, for the caller to withdraw
    once this has committed. Does not commit."""
    grant = account.external_account_id
    await db.delete(account)
    await db.flush()
    return grant


async def withdraw(grant: str | None) -> None:
    """Withdraw a grant no row refers to any more. Best effort: the row is
    already gone, and an authorizer that cannot be reached now must not turn
    a finished disconnect into an error."""
    authorizer = mail_authorizer()
    if grant is None or authorizer is None:
        return
    await _withdraw(authorizer, grant)


async def _withdraw(authorizer: MailAuthorizer, grant: str) -> None:
    try:
        await authorizer.revoke(grant)
    except MailAuthorizerError as error:
        # Left at the authorizer, the grant reads nothing of ours: no row
        # names it, so no turn is ever handed it. Logged for cleanup.
        logger.warning("Could not withdraw mailbox grant %s: %s", grant, error)
