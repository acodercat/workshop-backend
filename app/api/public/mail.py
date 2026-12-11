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

import re
from typing import Annotated
from urllib.parse import quote

import redis.asyncio as aioredis
from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, Request, status
from fastapi.responses import Response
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


@router.get("/mail-accounts/{mailbox_id}/messages/{message_id}/attachments")
@limiter.limit("60/minute")
async def read_mail_attachment(
    request: Request,
    mailbox_id: int,
    attachment_id: Annotated[str, Query(alias="id", min_length=1, max_length=8192)],
    filename: Annotated[str, Query(max_length=1024)] = "",
    message_id: MailMessageId = Path(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> Response:
    """One file of a message in the caller's mailbox. The bytes themselves:
    the page previews or saves them, and the provider's address stays here.
    ``filename`` finds the file when this read of the message does not carry
    ``id``. Reading it does not mark the message read."""
    file = await inbox.read_attachment(
        db, current_user.id, mailbox_id, message_id, attachment_id, filename
    )
    return Response(
        content=file.content,
        media_type=_media_type(file.mime_type),
        headers={
            "Content-Disposition": _disposition(file.filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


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


_MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,127}$")


def _media_type(value: str) -> str:
    """``value`` when it is a single media type, else a generic one. A
    parameter (``text/plain; charset=...``) is dropped: the bytes are the
    file, and a reflected parameter is a header the page does not need."""
    media = value.split(";", 1)[0].strip().lower()
    return media if _MEDIA_TYPE.fullmatch(media) else "application/octet-stream"


def _disposition(filename: str) -> str:
    """``Content-Disposition`` that saves ``filename``. Control characters
    and quotes cannot leave the header; the UTF-8 form keeps the real name."""
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in {'"', "\\"})
    name = name.strip() or "attachment"
    ascii_name = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\"} else "_" for ch in name
    )
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"
