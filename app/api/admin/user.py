"""The console's user directory — profile and credits.

- ``GET   /users``                              — search / filter / sort, with
  each user's invite code and total tokens.
- ``GET   /users/{id}``                         — profile + balance, with
  the user's session and turn counts.
- ``PATCH /users/{id}``                         — account status.
- ``GET   /users/{id}/credits/transactions``    — the user's ledger, as they see it.
- ``POST  /users/{id}/credits/adjustments``     — manual signed correction.

Deliberately absent: email edits, password resets and user creation
(the identity provider owns accounts; a user is created by their first
sign-in), deletion, impersonation.
"""

import sqlalchemy as sa
from fastapi import APIRouter, Query, status
from sqlalchemy import func, select

from app.api.admin.dependencies import StaffContext
from app.common.pagination import paginate
from app.common.search import ilike_contains
from app.errors import AdjustmentAlreadyAppliedError, UserNotFoundError
from app.models.invite_code import InviteCode
from app.models.invite_redemption import InviteRedemption
from app.models.user import User, UserStatus
from app.schemas.admin.user import (
    CreditAdjustmentCreate,
    CreditAdjustmentResponse,
    SortOrder,
    UserDetailResponse,
    UserListEntry,
    UserResponse,
    UserSortField,
    UserUpdate,
)
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.credits import CreditsTransactionEntry
from app.services import credits, session as session_service
from app.services.admin import AdminContext
from app.services.credits.rates import credits_from_micro, micro_from_credits

router = APIRouter(tags=["users"])

# ``apply_adjust`` still takes a real justification because
# ``scripts/adjust_credits.py`` passes an operator-typed ``--reason``.
# The console stopped asking for one, so it names itself instead; who
# made the correction is already on the same ledger reference as
# ``admin_id``.
_ADJUST_REASON = "admin console adjustment"


async def _get_or_404(ctx: AdminContext, user_id: int) -> User:
    """Load a user or raise 404. A plain PK lookup — the console has no
    ownership dimension to fold in."""
    user = await ctx.db.get(User, user_id)
    if user is None:
        raise UserNotFoundError(f"No user with id {user_id}.")
    return user


def _to_user_response(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        username=user.username,
        name=user.name,
        email=user.email,
        status=user.status,
        balance_credits=credits_from_micro(user.credit_balance),
        can_create_teams=user.can_create_teams,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


@router.get("/users", response_model=PaginatedResponse[UserListEntry])
async def list_users(
    ctx: StaffContext,
    q: str | None = Query(None, min_length=1, max_length=64, description="Matches name or email"),
    status_: UserStatus | None = Query(None, alias="status"),
    sort: UserSortField = Query(UserSortField.CREATED_AT),
    order: SortOrder = Query(SortOrder.DESC),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[UserListEntry]:
    """Return one page of the user directory, newest first unless sorted
    otherwise.

    One ``q`` searched across the two things an operator knows a person
    by: their name and their email. Not the username — it is generated
    (``hkgai_{id}``), and the console no longer shows it. Plain ILIKE — at
    the current user count a trigram index would be jewellery.

    Users who never signed in sort after the rest in either direction.
    The invite code comes from a join — a user redeems at most one — and
    the token totals from one grouped query for the page.
    """
    filters = []
    if q is not None:
        filters.append(
            sa.or_(
                ilike_contains(User.name, q),
                ilike_contains(User.email, q),
            )
        )
    if status_ is not None:
        filters.append(User.status == status_)

    column = User.created_at if sort is UserSortField.CREATED_AT else User.last_login_at
    sort_key = (column.asc() if order is SortOrder.ASC else column.desc()).nulls_last()

    total = await ctx.db.scalar(select(func.count()).select_from(User).where(*filters))
    rows = (
        await ctx.db.execute(
            paginate(
                select(User, InviteCode.code)
                .outerjoin(InviteRedemption, InviteRedemption.invitee_user_id == User.id)
                .outerjoin(InviteCode, InviteCode.id == InviteRedemption.invite_code_id)
                .where(*filters)
                # The id breaks ties in either direction: only its
                # uniqueness matters to the page boundary.
                .order_by(sort_key, User.id.desc()),
                page,
                page_size,
            )
        )
    ).all()
    tokens_by_user = await session_service.total_tokens_by_user(
        ctx.db, [user.id for user, _ in rows]
    )
    return PaginatedResponse(
        items=[
            UserListEntry(
                **_to_user_response(user).model_dump(),
                invite_code=invite_code,
                total_tokens=tokens_by_user.get(user.id, 0),
            )
            for user, invite_code in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/users/{user_id}", response_model=UserDetailResponse)
async def read_user(ctx: StaffContext, user_id: int) -> UserDetailResponse:
    """Return one user's profile and balance, and how many sessions and
    turns they have had."""
    user = await _get_or_404(ctx, user_id)
    counts = await session_service.conversation_counts(ctx.db, user.id)
    return UserDetailResponse(
        **_to_user_response(user).model_dump(),
        session_count=counts.sessions,
        turn_count=counts.turns,
    )


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user(ctx: StaffContext, user_id: int, body: UserUpdate) -> UserResponse:
    """Change a user's account status, or whether they may start teams.

    ``status`` takes effect on the user's next request: it is checked per
    request in the token decoder. Revoking ``can_create_teams`` stops new
    teams only; the teams the user already started stay. Both writes are
    inline, the same way the customer surface PATCHes ``session.title``:
    invariant-free columns have no service funnel to call.

    A no-op (every sent field already holds its value) returns the user
    without writing.
    """
    user = await _get_or_404(ctx, user_id)
    fields = body.model_dump(exclude_none=True)
    changed = {field for field, value in fields.items() if getattr(user, field) != value}
    if not changed:
        return _to_user_response(user)

    for field in changed:
        setattr(user, field, fields[field])
    await ctx.db.commit()

    return _to_user_response(user)


@router.get(
    "/users/{user_id}/credits/transactions",
    response_model=PaginatedResponse[CreditsTransactionEntry],
)
async def list_user_credit_transactions(
    ctx: StaffContext,
    user_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[CreditsTransactionEntry]:
    """Return one page of the user's transactions — the same collapsed,
    user-facing view the customer sees, because that is the view a
    customer disputes. No lazy sweep here: the console reads, it does
    not settle on the user's behalf."""
    user = await _get_or_404(ctx, user_id)
    rows, total = await credits.list_transactions(
        ctx.db,
        user_id=user.id,
        page=page,
        page_size=page_size,
    )
    return PaginatedResponse(
        items=[
            CreditsTransactionEntry(
                kind=row.kind,
                amount_credits=credits_from_micro(row.amount),
                at=row.at,
                ref=row.ref,
            )
            for row in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.post(
    "/users/{user_id}/credits/adjustments",
    response_model=CreditAdjustmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_credit_adjustment(
    ctx: StaffContext, user_id: int, body: CreditAdjustmentCreate
) -> CreditAdjustmentResponse:
    """Apply a manual signed correction to the user's balance.

    Goes through :func:`credits.apply_adjust` — the funnel that owns the
    ledger — with the operator recorded as ``admin_id`` on the ledger
    row's reference. The idempotency key is namespaced ``admin:`` so a
    console key can never collide with another producer's key in the
    ledger's UNIQUE column.
    """
    user = await _get_or_404(ctx, user_id)

    try:
        entry = await credits.apply_adjust(
            ctx.db,
            user_id=user.id,
            amount_micro=micro_from_credits(body.amount_credits),
            idempotency_key=f"admin:{body.idempotency_key}",
            reason=_ADJUST_REASON,
            admin_id=ctx.staff.id,
        )
        balance_micro = await credits.get_balance(ctx.db, user.id)
        await ctx.db.commit()
    except credits.AdjustmentAlreadyApplied as exc:
        raise AdjustmentAlreadyAppliedError(
            "An adjustment with this idempotency key was already applied."
        ) from exc

    return CreditAdjustmentResponse(
        ledger_id=entry.id,
        amount_credits=body.amount_credits,
        balance_credits=credits_from_micro(balance_micro),
    )
