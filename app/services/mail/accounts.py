"""A user's mailboxes: connecting one, reading them, disconnecting one.

Connecting takes two requests around a visit to the provider's consent page.
:func:`begin_connection` asks the authorizer for a grant and remembers, in
Redis, which grant this user is making on this provider;
:func:`finish_connection`, called when the user comes back, reads that grant
back and records it.

Nothing the user's browser brings back is trusted: the grant to finish is
the one this user started last, looked up by user and provider, and the
authorizer is asked who it belongs to and what it covers. Two refusals are
the user's to fix at the provider — they declined
(:class:`MailAuthorizationIncompleteError`), or finished with the mail
permission unticked (:class:`MailScopeMissingError`).

**No grant is left behind.** One that will not become a mailbox — refused,
unreadable, superseded by a newer attempt, beaten by a concurrent finish —
is revoked here, since a grant no row names is access the user can neither
see nor end. One that a change put out of use — replaced by a reconnect, or
disconnected — is returned to the caller to revoke once the change has
committed, so a rollback never leaves a row naming a revoked grant.

A provider holds one mailbox per user. Reconnecting replaces the grant in
place, so the sessions that had the mailbox on keep it.
"""

import logging

import redis.asyncio as aioredis
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailAuthorizationIncompleteError,
    MailConnectionSupersededError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.protocol import MailAuthorizer, MailAuthorizerError, MailProvider
from app.models.mail_account import MailAccount
from app.services.mail.authorizer import mail_authorizer
from config import settings

logger = logging.getLogger(__name__)

# Longer than a user takes at a consent page. A grant the user never
# finishes lapses at the authorizer; one they finish after this is revoked
# by the next attempt, or left for cleanup.
_PENDING_TTL_SECONDS = 600

# What a user's grants are made under at the authorizer: this prefix and
# their user id. The local and server deployments share one database, and
# so one set of user ids — sharing one Composio project is safe because of
# that, and only because of that.
_AUTHORIZER_USER_PREFIX = "hkgai-office"

# The one-mailbox-per-provider rule, which a concurrent finish runs into.
_ONE_PER_PROVIDER = "uq_mail_account_user_id_provider"


def _pending_key(user_id: int, provider: MailProvider) -> str:
    """The grant this user is making on this provider. One per pair: a
    second attempt replaces the first, so finishing always takes the one
    they started last — the one they meant."""
    return f"mail_authorization:{user_id}:{provider.value}"


def _stored_grant_id(stored: object) -> str | None:
    """A grant id as Redis hands it back. The client decodes responses, but
    its type stubs cannot know that and promise bytes too."""
    if stored is None:
        return None
    return stored.decode() if isinstance(stored, bytes) else str(stored)


def authorizer_user_id(user_id: int) -> str:
    """The name a user's grants are made under at the authorizer."""
    return f"{_AUTHORIZER_USER_PREFIX}:{user_id}"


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
    user to. An attempt this replaces is revoked: finished late in another
    tab, it would otherwise become a grant nothing names.

    Raises:
        MailProviderUnavailableError: the provider is not offered, or the
            authorizer could not be reached.
    """
    authorizer = _authorizer_for(provider)
    return_url = f"{settings.mail_authorization_return_url}?provider={provider.value}"
    try:
        pending = await authorizer.begin(authorizer_user_id(user_id), provider, return_url)
    except MailAuthorizerError as error:
        raise MailProviderUnavailableError(str(error)) from error
    superseded = _stored_grant_id(
        await redis.set(
            _pending_key(user_id, provider), pending.grant_id, ex=_PENDING_TTL_SECONDS, get=True
        )
    )
    if superseded is not None:
        await _revoke(authorizer, superseded)
    return pending.authorization_url


async def finish_connection(
    db: AsyncSession, redis: aioredis.Redis, user_id: int, provider: MailProvider
) -> tuple[MailAccount, str | None]:
    """Record the grant the user just made. Returns the mailbox and the
    grant it replaced, for the caller to revoke once this has committed.

    Does not commit.

    Raises:
        MailAuthorizationExpiredError: no grant of this user's is in progress.
        MailAuthorizationIncompleteError: the provider granted nothing.
        MailScopeMissingError: the grant does not cover the mailbox.
        MailConnectionSupersededError: a concurrent finish recorded the
            mailbox first.
        MailProviderUnavailableError: the authorizer could not be reached,
            or answered for someone else.
    """
    authorizer = _authorizer_for(provider)
    # Taken, not read: the same return replayed — a reload, a second tab —
    # finds nothing to finish.
    grant_id = _stored_grant_id(await redis.getdel(_pending_key(user_id, provider)))
    if grant_id is None:
        raise MailAuthorizationExpiredError("No mailbox connection in progress")
    try:
        grant = await authorizer.read(grant_id)
    except MailAuthorizerError as error:
        await _revoke(authorizer, grant_id)
        raise MailProviderUnavailableError(str(error)) from error

    owner = authorizer_user_id(user_id)
    if grant.owner_id != owner:
        # The id came from this user's own ``begin``, so this is the
        # authorizer misbehaving, not the user — and the grant is not ours
        # to revoke.
        logger.error("Mailbox grant %s is not under %s at the authorizer", grant_id, owner)
        raise MailProviderUnavailableError("The authorizer answered for another user")
    if not grant.active:
        await _revoke(authorizer, grant_id)
        raise MailAuthorizationIncompleteError("The provider did not grant access")
    if not grant.can_read_mail:
        await _revoke(authorizer, grant_id)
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
            external_account_id=grant_id,
            external_user_id=owner,
            address=grant.address,
        )
        db.add(account)
    else:
        if account.external_account_id != grant_id:
            replaced = account.external_account_id
        account.external_account_id = grant_id
        account.external_user_id = owner
        account.address = grant.address
    try:
        await db.flush()
    except IntegrityError as error:
        # Nothing to lock while the row does not exist yet, so two finishes
        # can both insert; the second runs into the one-per-provider rule.
        if _ONE_PER_PROVIDER not in str(error.orig):
            raise
        await _revoke(authorizer, grant_id)
        raise MailConnectionSupersededError("The mailbox was connected concurrently") from None
    return account, replaced


async def disconnect(db: AsyncSession, user_id: int, account_id: int) -> str:
    """Forget the user's mailbox ``account_id``; returns the grant it named,
    for the caller to revoke once this has committed. Read off the deleted
    row itself, so a reconnect that replaced the grant in the meantime is the
    one revoked, not the grant it replaced. Does not commit.

    Raises:
        MailAccountNotFoundError: no such mailbox of theirs.
    """
    grant_id = await db.scalar(
        delete(MailAccount)
        .where(MailAccount.id == account_id, MailAccount.user_id == user_id)
        .returning(MailAccount.external_account_id)
    )
    if grant_id is None:
        raise MailAccountNotFoundError(f"Mailbox {account_id} not found")
    return grant_id


async def revoke(grant_id: str | None) -> None:
    """Revoke a grant no row names any more. Best effort: the row is already
    gone, and an authorizer that cannot be reached now must not turn a
    finished change into an error."""
    authorizer = mail_authorizer()
    if grant_id is None or authorizer is None:
        return
    await _revoke(authorizer, grant_id)


async def _revoke(authorizer: MailAuthorizer, grant_id: str) -> None:
    try:
        await authorizer.revoke(grant_id)
    except MailAuthorizerError as error:
        # Left at the authorizer, the grant reads nothing of ours: no row
        # names it, so no turn is ever handed it. Logged for cleanup.
        logger.warning("Could not revoke mailbox grant %s: %s", grant_id, error)
