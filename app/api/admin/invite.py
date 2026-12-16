"""Invite codes and redemptions — the console's view of the front door.

- ``GET   /invite-codes?origin=&q=``  — every code, operator and referral.
- ``POST  /invite-codes``             — issue a batch of ``SYSTEM`` codes.
- ``PATCH /invite-codes/{code_id}``   — disable or re-enable a code.
- ``GET   /invite-redemptions``       — who joined on whose code, by code or referrer.

Registering through this app takes one of its invite codes (the account
itself is created at Meeting, which is shown the deployment's own
invitation), so this is the growth funnel: issuing is how an operator
lets someone register, and the redemption list is the referral trail
behind every referral reward.

Issuing goes through :func:`app.services.invite.create_invite_code` — the
same service the referral codes come from, so code generation, the
origin/owner consistency check and collision retry are not
re-implemented here.
"""

import sqlalchemy as sa
from fastapi import APIRouter, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from app.api.admin.dependencies import StaffContext
from app.common.pagination import paginate
from app.common.search import ilike_contains
from app.errors import InviteCodeCapacityError, InviteCodeNotFoundError
from app.models.invite_code import InviteCode, InviteCodeOrigin
from app.models.invite_redemption import InviteRedemption
from app.models.user import User
from app.schemas.admin.invite import (
    InviteCodeCreate,
    InviteCodeResponse,
    InviteCodeUpdate,
    InviteRedemptionResponse,
)
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.services import invite as invite_service, user as user_service

router = APIRouter(tags=["invites"])


def _to_code_response(code: InviteCode, owner_username: str | None) -> InviteCodeResponse:
    return InviteCodeResponse(
        id=code.id,
        code=code.code,
        origin=code.origin,
        owner_user_id=code.owner_user_id,
        owner_username=owner_username,
        max_uses=code.max_uses,
        used_count=code.used_count,
        enabled=code.enabled,
        note=code.note,
        expires_at=code.expires_at,
        created_at=code.created_at,
    )


@router.get("/invite-codes", response_model=PaginatedResponse[InviteCodeResponse])
async def list_invite_codes(
    ctx: StaffContext,
    origin: InviteCodeOrigin | None = Query(None),
    q: str | None = Query(None, min_length=1, max_length=64),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[InviteCodeResponse]:
    """Return one page of invite codes, newest first.

    ``?origin=SYSTEM`` is the operator view — the codes the platform
    issued, as opposed to the per-user referral codes, which outnumber them.
    """
    filters = []
    if origin is not None:
        filters.append(InviteCode.origin == origin)
    if q is not None:
        filters.append(
            sa.or_(ilike_contains(InviteCode.code, q), ilike_contains(InviteCode.note, q))
        )

    total = await ctx.db.scalar(select(func.count()).select_from(InviteCode).where(*filters))
    rows = (
        await ctx.db.execute(
            paginate(
                select(InviteCode, User.username)
                .outerjoin(User, User.id == InviteCode.owner_user_id)
                .where(*filters)
                .order_by(InviteCode.created_at.desc(), InviteCode.id.desc()),
                page,
                page_size,
            )
        )
    ).all()

    return PaginatedResponse(
        items=[_to_code_response(code, username) for code, username in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.post(
    "/invite-codes",
    response_model=list[InviteCodeResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_invite_codes(
    ctx: StaffContext, body: InviteCodeCreate
) -> list[InviteCodeResponse]:
    """Issue ``body.count`` ``SYSTEM`` invite codes in one transaction, so
    a batch is either all there or not at all."""
    codes = []
    for _ in range(body.count):
        codes.append(
            await invite_service.create_invite_code(
                ctx.db,
                origin=InviteCodeOrigin.SYSTEM,
                max_uses=body.max_uses,
                expires_at=body.expires_at,
                note=body.note,
            )
        )
    await ctx.db.commit()
    # No refresh: the INSERT returns the server defaults (``created_at``,
    # ``used_count``, ``enabled``) and the session does not expire on commit.
    return [_to_code_response(code, None) for code in codes]


@router.patch("/invite-codes/{code_id}", response_model=InviteCodeResponse)
async def update_invite_code(
    ctx: StaffContext, code_id: int, body: InviteCodeUpdate
) -> InviteCodeResponse:
    """Disable or re-enable a code, or change its capacity. A no-op
    returns the row without writing, same as the other console PATCHes.

    The row is locked first: a registration landing between the
    ``used_count`` check and the write would otherwise leave the new cap
    below it, and the CHECK constraint would fail the request instead of
    the check refusing it.
    """
    code = await ctx.db.get(InviteCode, code_id, with_for_update=True)
    if code is None:
        raise InviteCodeNotFoundError(f"No invite code with id {code_id}.")
    if body.max_uses is not None:
        if code.origin is InviteCodeOrigin.REFERRAL:
            raise InviteCodeCapacityError("A referral code has no capacity to set.")
        if body.max_uses < code.used_count:
            raise InviteCodeCapacityError(
                f"The code has admitted {code.used_count} already.",
                details={"used_count": code.used_count},
            )
    owner_username, _ = await user_service.owner_identity(ctx.db, code.owner_user_id)

    changed = False
    if body.enabled is not None and code.enabled != body.enabled:
        code.enabled = body.enabled
        changed = True
    if body.max_uses is not None and code.max_uses != body.max_uses:
        code.max_uses = body.max_uses
        changed = True
    if changed:
        await ctx.db.commit()
    return _to_code_response(code, owner_username)


@router.get(
    "/invite-redemptions",
    response_model=PaginatedResponse[InviteRedemptionResponse],
)
async def list_invite_redemptions(
    ctx: StaffContext,
    invite_code_id: int | None = Query(None),
    referrer_user_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[InviteRedemptionResponse]:
    """Return one page of redemptions, newest first.

    Two joins onto ``user`` — invitee and referrer — so the row reads as
    the relationship it records rather than a pair of ids.
    ``?invite_code_id=`` is everyone who joined on one code.
    ``?referrer_user_id=`` is one person's referral tree, one level
    deep, which is the only depth a referral reward is paid on.
    """
    invitee = aliased(User)
    referrer = aliased(User)

    filters = []
    if invite_code_id is not None:
        filters.append(InviteRedemption.invite_code_id == invite_code_id)
    if referrer_user_id is not None:
        filters.append(InviteRedemption.referrer_user_id == referrer_user_id)

    total = await ctx.db.scalar(select(func.count()).select_from(InviteRedemption).where(*filters))
    rows = (
        await ctx.db.execute(
            paginate(
                select(
                    InviteRedemption,
                    InviteCode,
                    invitee.name,
                    invitee.email,
                    referrer.name,
                    referrer.email,
                )
                .join(InviteCode, InviteCode.id == InviteRedemption.invite_code_id)
                .join(invitee, invitee.id == InviteRedemption.invitee_user_id)
                .outerjoin(referrer, referrer.id == InviteRedemption.referrer_user_id)
                .where(*filters)
                .order_by(InviteRedemption.created_at.desc(), InviteRedemption.id.desc()),
                page,
                page_size,
            )
        )
    ).all()

    return PaginatedResponse(
        items=[
            InviteRedemptionResponse(
                id=redemption.id,
                code=code.code,
                origin=code.origin,
                invitee_user_id=redemption.invitee_user_id,
                invitee_name=invitee_name,
                invitee_email=invitee_email,
                referrer_user_id=redemption.referrer_user_id,
                referrer_name=referrer_name,
                referrer_email=referrer_email,
                created_at=redemption.created_at,
            )
            for (
                redemption,
                code,
                invitee_name,
                invitee_email,
                referrer_name,
                referrer_email,
            ) in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )
