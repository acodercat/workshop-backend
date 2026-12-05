"""The caller's chat accounts: connecting the ones they reach their agent
from.

An account is connected by scanning a QR code with the platform's app
(``/im/qr-logins``, polled until the user confirms there, deleted when
they walk away). The rules — one
account per platform, who an account answers, claim codes — live in
:mod:`app.services.im.accounts`.

Every change tells the IM gateway after it commits, so the account's
channel opens or closes at once, and then has the platform let go of the
credential the change put out of use.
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
    return [
        ImPlatformResponse.of(spec.platform, connected.get(spec.platform))
        for spec in offered_specs()
    ]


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
    connected. Two kinds of over: ``expired`` (200) is the platform letting
    the code lapse — the page offers a new one; 410 ``im_qr_login_expired``
    is an id that names no live attempt of the caller's."""
    outcome = await qr_logins.poll_qr_login(db, redis, current_user.id, login_id)
    if isinstance(outcome, QrPending):
        return ImQrLoginStatusResponse(
            status="scanned" if outcome.scanned else "pending", qr_content=outcome.qr_content
        )
    if isinstance(outcome, QrExpired):
        return ImQrLoginStatusResponse(status="expired")
    try:
        await db.commit()
    except Exception:
        await qr_logins.undo_connected(redis, login_id)
        raise
    await accounts.notify_accounts_changed(redis)
    await accounts.release(outcome.replaced)
    return ImQrLoginStatusResponse(status="connected", connection=ImConnectionResponse.of(outcome))


@router.delete("/im/qr-logins/{login_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_im_qr_login(
    login_id: str,
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """The caller closed the QR login without finishing it. Idempotent, and
    the same answer for an id that is not theirs."""
    await qr_logins.cancel_qr_login(redis, current_user.id, login_id)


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
    stale = await accounts.disconnect_account(db, redis, account)
    await db.commit()
    await accounts.notify_accounts_changed(redis)
    await accounts.release(stale)
