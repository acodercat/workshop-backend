"""The console's platform-wide session list.

- ``GET /sessions`` — every session, newest activity first, soft-deleted
  included, with the owner on the row.

**There is exactly one route here, and no ``GET /sessions/{id}``.** A
conversation is the most private thing the platform holds, and no
question this surface exists to answer needs one — so the read does not
exist. What the row carries instead
is usage: ``turn_count`` / ``total_tokens`` / ``spent_credits`` answer
"was this session expensive, and why" without anyone reading a word the
user wrote.

The per-user view of the same rows lives in :mod:`app.api.admin.user`
(``GET /users/{id}/sessions``). This one differs by the owner column and
nothing else — same ordering, same page size, same soft-delete policy,
same usage columns — so an operator who learns one list can read the
other.
"""

from fastapi import APIRouter, Query
from sqlalchemy import func, or_, select

from app.api.admin.dependencies import StaffContext
from app.api.admin.session_rows import session_responses
from app.api.admin.window import OptionalWindowDays
from app.common.business_time import window_start
from app.common.pagination import paginate
from app.common.search import ilike_contains
from app.models.session import Session
from app.models.user import User
from app.schemas.admin.session import SessionWithOwnerResponse
from app.schemas.collection_response import PaginatedResponse, PaginationMeta

router = APIRouter(tags=["sessions"])


@router.get("/sessions", response_model=PaginatedResponse[SessionWithOwnerResponse])
async def list_sessions(
    ctx: StaffContext,
    days: OptionalWindowDays,
    q: str | None = Query(
        None, min_length=1, max_length=64, description="Matches the owner's username or name"
    ),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> PaginatedResponse[SessionWithOwnerResponse]:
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
    count conversations started, not touched.)

    ``q`` finds a person's sessions by the two names the owner column
    shows. Never the title: what a user called a conversation is theirs,
    and this list exists to answer questions without reading it.
    """
    filters = []
    if days is not None:
        filters.append(Session.updated_at >= window_start(days))
    if q is not None:
        filters.append(or_(ilike_contains(User.username, q), ilike_contains(User.name, q)))

    # Counted under the same filters, and over the same join, as the
    # page: a total that answered a wider question than the rows beneath
    # it would put a page count on a list that cannot fill it.
    total = await ctx.db.scalar(
        select(func.count())
        .select_from(Session)
        .join(User, User.id == Session.user_id)
        .where(*filters)
    )
    # The owner is joined rather than resolved per row: the list is read
    # as "whose session is this", and a page of rows must not become a
    # page of lookups. Both name columns come off the one join — the console
    # shows a username with the display name under it, and fetching the
    # second separately would be the per-row lookup this avoids. Inner is
    # safe: ``session.user_id`` is NOT NULL with a cascading FK, so every
    # row the ``total`` counts has an owner to join.
    #
    # ``id`` breaks ties on ``updated_at`` so a row cannot appear on two
    # pages or none: OFFSET paging over a non-deterministic sort is free
    # to reorder equal keys between requests. ``ix_session_updated_at``
    # is keyed on both, in this direction, so the sort is read off the
    # index rather than done.
    rows = (
        await ctx.db.execute(
            paginate(
                select(Session, User.username, User.name)
                .join(User, User.id == Session.user_id)
                .where(*filters)
                .order_by(Session.updated_at.desc(), Session.id.desc()),
                page,
                page_size,
            )
        )
    ).all()

    responses = await session_responses(ctx.db, [session for session, _, _ in rows])
    return PaginatedResponse(
        items=[
            SessionWithOwnerResponse(
                **response.model_dump(),
                user_id=session.user_id,
                owner_username=owner_username,
                owner_name=owner_name,
            )
            for response, (session, owner_username, owner_name) in zip(responses, rows, strict=True)
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )
