"""The caller's mailboxes: connecting the ones their agent may read, the
mail page's listing and reading of them and the replies sent from it, and
what became of the emails the agent drafted from them.

Connecting is two requests around the provider's consent page:
``POST /mail-accounts/authorizations`` returns the page to send
the user to, and ``POST /mail-accounts`` — made when the user comes back —
records the grant. The rules live in :mod:`app.services.mail.accounts`.

A replaced or disconnected grant is revoked in the background, after the
change has committed, so a rollback never leaves a row naming a revoked
grant.
"""

import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db, get_redis
from app.auth import authenticate_and_get_user
from app.integrations.mail.protocol import MailFolder
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.mail import (
    EmailDraftOutcomeSummary,
    MailAccountCreate,
    MailAccountResponse,
    MailAuthorizationCreate,
    MailAuthorizationResponse,
    MailMessageId,
    MailMessagePage,
    MailMessageResponse,
    MailProviderResponse,
    MailReplyCreate,
)
from app.services.mail import accounts, email_drafts, inbox
from app.services.mail.deployment import offered_providers
from config import settings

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
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailAuthorizationResponse:
    """Start connecting a mailbox: the page the user grants access on."""
    url = await accounts.begin_connection(db, redis, current_user.id, body.provider)
    return MailAuthorizationResponse(authorization_url=url)


@router.post("/mail-accounts", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def connect_mail_account(
    request: Request,
    body: MailAccountCreate,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailAccountResponse:
    """Record the grant the caller just made on ``provider``; a reconnect
    replaces the mailbox's grant in place."""
    account = await accounts.finish_connection(
        db, redis, current_user.id, body.provider, defer=background_tasks.add_task
    )
    await db.refresh(account)
    return MailAccountResponse.of(account)


@router.delete("/mail-accounts/{mailbox_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_mail_account(
    mailbox_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Disconnect the caller's mailbox: every session stops reading it, and
    its grant — and any reconnect in progress — is revoked."""
    await accounts.disconnect(
        db, redis, current_user.id, mailbox_id, defer=background_tasks.add_task
    )
    await db.commit()


@router.get("/mail-accounts/{mailbox_id}/messages")
@limiter.limit("60/minute")
async def list_mail_messages(
    request: Request,
    mailbox_id: int,
    folder: MailFolder = MailFolder.INBOX,
    query: str = Query("", max_length=200),
    cursor: str | None = Query(None, max_length=4096),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailMessagePage:
    """A page of the caller's mailbox's ``folder``, newest first: the
    messages matching ``query`` within it, from ``cursor`` — the previous
    page's ``next_cursor``."""
    page = await inbox.list_messages(
        db, current_user.id, mailbox_id, folder, query=query.strip(), cursor=cursor
    )
    return MailMessagePage.model_validate(page)


@router.get("/mail-accounts/{mailbox_id}/messages/{message_id}")
@limiter.limit("60/minute")
async def read_mail_message(
    request: Request,
    mailbox_id: int,
    message_id: MailMessageId = Path(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> MailMessageResponse:
    """One message in the caller's mailbox, its body as plain text and, for
    an HTML mail, as HTML safe to show. Reading it does not mark it read."""
    message = await inbox.read_message(db, current_user.id, mailbox_id, message_id)
    return MailMessageResponse.of(message)


@router.post(
    "/mail-accounts/{mailbox_id}/messages/{message_id}/replies",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit(settings.rate_limit_email_draft)
async def reply_to_mail_message(
    request: Request,
    body: MailReplyCreate,
    mailbox_id: int,
    message_id: MailMessageId = Path(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Send the caller's own reply to a message, to its sender in its
    conversation. Never retried: an answer that does not come back is
    ``email_send_unconfirmed``."""
    await inbox.reply(db, current_user.id, mailbox_id, message_id, body.body)


@router.get("/email-draft-outcomes")
async def list_email_draft_outcomes(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[EmailDraftOutcomeSummary]:
    """The emails the caller's agent drafted and they acted on — sent,
    saved, or clicked without hearing back — across their sessions, newest
    first."""
    rows, total = await email_drafts.list_user_outcomes(db, current_user.id, page, page_size)
    return PaginatedResponse(
        items=[EmailDraftOutcomeSummary.of(outcome, title) for outcome, title in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )
