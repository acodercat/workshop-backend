"""The caller's chat accounts: connecting the ones they reach their agent
from.

A platform is connected one of two ways, and ``GET /im/platforms`` says
which: by scanning a QR code (``/im/qr-logins``, polled until the user
confirms in the app), or with secrets copied from the platform's console
(``POST /im/accounts``). The rules — one account per platform, who an
account answers, claim codes — live in :mod:`app.services.im.accounts`.
Every change tells the IM gateway after it commits, so the account's
channel opens or closes at once.
"""

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db, get_redis
from app.auth import authenticate_and_get_user
from app.integrations.im.protocol import QrExpired, QrPending
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.im import (
    ImClaimCodeResponse,
    ImConnectionResponse,
    ImPlatformResponse,
    ImQrLoginCreate,
    ImQrLoginResponse,
    ImQrLoginStatusResponse,
    ImSecretConnectCreate,
)
from app.services.im import accounts, qr_logins
from app.services.im.platforms import offered_specs

router = APIRouter(tags=["im"])


@router.get("/im/platforms")
async def list_im_platforms(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> list[ImPlatformResponse]:
    """Every platform the caller can connect an account on, in the page's
    order, with their account there if they have one."""
    connected = {
        account.platform: account for account in await accounts.list_accounts(db, current_user.id)
    }
    return [ImPlatformResponse.of(spec, connected.get(spec.platform)) for spec in offered_specs()]


@router.post("/im/qr-logins", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def begin_im_qr_login(
    request: Request,
    body: ImQrLoginCreate,
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> ImQrLoginResponse:
    """Start connecting an account by QR code."""
    login = await qr_logins.begin_qr_login(redis, current_user.id, body.platform)
    return ImQrLoginResponse(login_id=login.login_id, qr_content=login.qr_content)


@router.get("/im/qr-logins/{login_id}")
# Polled every two seconds while the user scans: 30 a minute, with room for
# a second tab.
@limiter.limit("60/minute")
async def read_im_qr_login(
    request: Request,
    login_id: str,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> ImQrLoginStatusResponse:
    """Where the caller's QR login stands; once confirmed, the account is
    connected."""
    outcome = await qr_logins.poll_qr_login(db, redis, current_user.id, login_id)
    if isinstance(outcome, QrPending):
        return ImQrLoginStatusResponse(status="scanned" if outcome.scanned else "pending")
    if isinstance(outcome, QrExpired):
        return ImQrLoginStatusResponse(status="expired")
    await db.commit()
    await accounts.notify_accounts_changed(redis)
    return ImQrLoginStatusResponse(status="connected", connection=ImConnectionResponse.of(outcome))


@router.post("/im/accounts", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def connect_im_account(
    request: Request,
    body: ImSecretConnectCreate,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> ImConnectionResponse:
    """Connect an account with secrets from the platform's console."""
    connection = await accounts.connect_with_secrets(
        db, redis, user_id=current_user.id, platform=body.platform, secrets_entered=body.secrets
    )
    await db.commit()
    await accounts.notify_accounts_changed(redis)
    return ImConnectionResponse.of(connection)


@router.post("/im/accounts/{account_id}/claim-codes", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def issue_im_claim_code(
    request: Request,
    account_id: int,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> ImClaimCodeResponse:
    """A fresh claim code for the caller's account, replacing the last."""
    account = await accounts.get_account(db, current_user.id, account_id)
    return ImClaimCodeResponse.of(await accounts.issue_claim_code(redis, account.id))


@router.delete("/im/accounts/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_im_account(
    account_id: int,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Disconnect the caller's account: its credential and chats are
    forgotten, and the gateway lets its channel go."""
    account = await accounts.get_account(db, current_user.id, account_id)
    await accounts.disconnect_account(db, redis, account)
    await db.commit()
    await accounts.notify_accounts_changed(redis)
