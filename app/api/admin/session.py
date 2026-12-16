"""The console's platform-wide session list.

- ``GET /sessions`` — every session, newest activity first, soft-deleted
  included; ``?user_id=`` keeps one user's, for their page.

**Whose, but not what.** A row says whose session it is — the owner's
name and email, as the user directory names an account — how much it ran
and how it ended: ``turn_count`` / ``total_tokens``, and
``last_termination_reason`` for which failure a failed one hit. It does
not say what it was about: no title, no search and no
``GET /sessions/{id}`` — a conversation is the most private thing the
platform holds, and no question this surface exists to answer needs one.
"""

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.admin.dependencies import StaffContext
from app.api.admin.window import OptionalWindowDays
from app.common.business_time import window_start
from app.common.pagination import paginate
from app.models.session import Session, SessionStatus
from app.models.user import User
from app.schemas.admin.session import SessionResponse
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.services import session as session_service

router = APIRouter(tags=["sessions"])


@router.get("/sessions", response_model=PaginatedResponse[SessionResponse])
async def list_sessions(
    ctx: StaffContext,
    days: OptionalWindowDays,
    status: SessionStatus | None = Query(None, description="Only sessions in this status"),
    user_id: int | None = Query(None, description="Only this user's sessions"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[SessionResponse]:
    """Return one page of every session on the platform, most recently
    active first — **including soft-deleted ones**, ``deleted_at``
    visible. The customer list hides those; support is often asked about
    exactly them.

    ``days`` cuts on ``updated_at``, the column this list is sorted by
    and the one it shows: filtering on anything else would order rows by
    a date the operator cannot see and hide rows whose visible date is
    inside the window. It also costs nothing —
    ``ix_session_updated_at`` leads on that column in this direction, so
    the filter becomes a range on the index the sort already reads.
    (The conversation *statistics* cut on ``created_at`` instead: they
    count conversations started, not touched.) ``status`` keeps the
    sessions in one status; ``user_id`` keeps one user's, which is the
    list on that user's page.
    """
    filters = []
    if days is not None:
        filters.append(Session.updated_at >= window_start(days))
    if status is not None:
        filters.append(Session.status == status)
    if user_id is not None:
        filters.append(Session.user_id == user_id)

    total = await ctx.db.scalar(select(func.count()).select_from(Session).where(*filters))
    # ``id`` breaks ties on ``updated_at`` so a row cannot appear on two
    # pages or none: OFFSET paging over a non-deterministic sort is free
    # to reorder equal keys between requests. ``ix_session_updated_at``
    # is keyed on both, in this direction, so the sort is read off the
    # index rather than done.
    rows = (
        await ctx.db.execute(
            paginate(
                select(Session, session_service.last_termination_reason(), User.name, User.email)
                .join(User, User.id == Session.user_id)
                .where(*filters)
                .order_by(Session.updated_at.desc(), Session.id.desc()),
                page,
                page_size,
            )
        )
    ).all()

    # Usage for the whole page in one grouped query, not one per row. A
    # session that has run nothing is absent from it, so it is read
    # through a default.
    usage_by_session = await session_service.per_session_usage(
        ctx.db, [session.id for session, *_ in rows]
    )
    items = []
    for session, last_termination_reason, user_name, user_email in rows:
        usage = usage_by_session.get(session.id, session_service.NO_TURN_USAGE)
        items.append(
            SessionResponse(
                id=session.id,
                user_id=session.user_id,
                user_name=user_name,
                user_email=user_email,
                status=session.status,
                last_termination_reason=last_termination_reason,
                turn_count=usage.turn_count,
                total_tokens=usage.total_tokens,
                created_at=session.created_at,
                updated_at=session.updated_at,
                deleted_at=session.deleted_at,
            )
        )
    return PaginatedResponse(
        items=items,
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )
