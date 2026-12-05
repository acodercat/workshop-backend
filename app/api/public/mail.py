"""The caller's mailboxes: connecting the ones their agent may read.

Connecting is two requests around the provider's consent page:
``POST /mail-accounts/authorizations`` returns the page to send
the user to, and ``POST /mail-accounts`` — made when the user comes back —
records the grant. The rules live in :mod:`app.services.mail.accounts`.

A replaced or disconnected grant is revoked only after the change has
committed, so a rollback never leaves a row naming a revoked grant; a new
grant whose commit fails is revoked instead, so it is not left behind.
"""

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db, get_redis
from app.auth import authenticate_and_get_user
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.mail import (
    MailAccountCreate,
    MailAccountResponse,
    MailAuthorizationCreate,
    MailAuthorizationResponse,
    MailProviderResponse,
)
from app.services import composio_grants
from app.services.mail import accounts
from app.services.mail.deployment import offered_providers

router = APIRouter(tags=["mail"])


@router.get("/mail-accounts")
async def list_mail_accounts(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[MailProviderResponse]:
    """Every provider the caller can connect a mailbox on, in the page's
    order, with their mailbox there if they have one."""
    connected = {
        account.provider: account for account in await accounts.list_accounts(db, current_user.id)
    }
    return [
        MailProviderResponse.of(provider, connected.get(provider))
        for provider in offered_providers()
    ]


@router.post("/mail-accounts/authorizations", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def begin_mail_authorization(
    request: Request,
    body: MailAuthorizationCreate,
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailAuthorizationResponse:
    """Start connecting a mailbox: the page the user grants access on."""
    url = await accounts.begin_connection(redis, current_user.id, body.provider)
    return MailAuthorizationResponse(authorization_url=url)


@router.post("/mail-accounts", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def connect_mail_account(
    request: Request,
    body: MailAccountCreate,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailAccountResponse:
    """Record the grant the caller just made on ``provider``; a reconnect
    replaces the mailbox's grant in place."""
    account, replaced = await accounts.finish_connection(db, redis, current_user.id, body.provider)
    grant_id = account.external_account_id
    try:
        await db.commit()
    except Exception:
        await composio_grants.revoke(grant_id)
        raise
    await db.refresh(account)
    if replaced is not None:
        await composio_grants.revoke(replaced)
    return MailAccountResponse.of(account)


@router.delete("/mail-accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_mail_account(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Disconnect the caller's mailbox: every session stops reading it, and
    its grant — and any reconnect in progress — is revoked."""
    grant_ids = await accounts.disconnect(db, redis, current_user.id, account_id)
    await db.commit()
    for grant_id in grant_ids:
        await composio_grants.revoke(grant_id)
