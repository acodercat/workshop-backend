"""Dashboard aggregates: credits, check-ins, accounts, conversations, tokens.

- ``GET /stats/credits``          — tiles, daily series, spend by model.
- ``GET /stats/user-activity``     — the spend ranking, ``order`` picks which.
- ``GET /stats/check-in-activity`` — the check-in ranking, likewise.
- ``GET /stats/check-ins``        — daily-check-in engagement.
- ``GET /stats/users``            — new accounts in the window, per day and per invite code, and the total.
- ``GET /stats/active-users``     — users who sent a message, in the window and per day.
- ``GET /stats/sessions``         — conversations opened in the window.
- ``GET /stats/tokens``           — tokens burned in the window, per day and per model.
- ``GET /stats/user-tokens``      — the token ranking, ``order`` picks which.
- ``GET /stats/turns``            — how finished turns ended, per day and per reason.
- ``GET /stats/turn-latency``     — how long completed turns took, overall and per model.
- ``GET /stats/retention``        — new users' first-week activation and second-week return.

Under ``/stats``, not ``/metrics``: the ASGI factory already serves
Prometheus at ``/metrics`` on both apps.

The console has no way to read one customer's content at all; these are
counts, never a conversation.

**No aggregation lives in this module.** Each figure is computed by
whichever domain owns the table it comes from — the ledger's four by
:mod:`app.services.credits.analytics`, check-ins by
:mod:`app.services.check_in`, registrations by
:mod:`app.services.user.stats`, tokens by
:mod:`app.services.session.stats`. Folding any of them into
``/stats/credits`` would make the credits module answer for a table it
does not own — which is why this module is a row of narrow endpoints
rather than one fat one, and why a new figure arrives as another
endpoint rather than another field.

The converse holds too: a *presentation* of a figure is not a new
figure. The two rankings each answer one question and sort the answer
two ways, so each is one endpoint with an ``order``, not one path per
sort — a path per ordering is how ``recent-check-ins`` came to exist
with nothing calling it.
"""

from fastapi import APIRouter, Query

from app.api.admin.dependencies import StaffContext
from app.api.admin.window import WindowDays
from app.common.business_time import window_start
from app.schemas.admin.stats import (
    ActiveUserStatsResponse,
    CheckInActivityEntry,
    CheckInStatsResponse,
    CreditsStatsResponse,
    DailyCountPoint,
    DailyRegistrationPoint,
    DailySpendPoint,
    DailyTokensPoint,
    DailyTurnsPoint,
    InviteCodeEntry,
    ModelLatencyEntry,
    ModelSpendEntry,
    ModelTokensEntry,
    RetentionStatsResponse,
    SessionStatsResponse,
    StopReasonEntry,
    TokenStatsResponse,
    TurnLatencyResponse,
    TurnStatsResponse,
    UserActivityEntry,
    UserStatsResponse,
    UserTokenEntry,
)
from app.services import check_in, session as session_service, user as user_service
from app.services.credits import analytics
from app.services.credits.analytics import UserActivityOrder
from app.services.credits.rates import credits_from_micro

router = APIRouter(tags=["stats"])


@router.get("/stats/credits", response_model=CreditsStatsResponse)
async def read_credits_stats(
    ctx: StaffContext,
    days: WindowDays,
) -> CreditsStatsResponse:
    """Return the dashboard's headline figures for the trailing window."""
    summary = await analytics.summarize(ctx.db, days=days)
    return CreditsStatsResponse(
        days=days,
        spend_credits=credits_from_micro(summary.spend_micro),
        granted_credits=credits_from_micro(summary.granted_micro),
        granted_free_credits=credits_from_micro(summary.granted_free_micro),
        clawed_back_credits=credits_from_micro(summary.clawed_back_micro),
        active_users=summary.active_users,
        settled_turns=summary.settled_turns,
        outstanding_credits=credits_from_micro(summary.outstanding_micro),
        daily=[
            DailySpendPoint(day=point.day, spend_credits=credits_from_micro(point.spend_micro))
            for point in summary.daily
        ],
        by_model=[
            ModelSpendEntry(
                model_id=entry.model_id,
                spend_credits=credits_from_micro(entry.spend_micro),
            )
            for entry in summary.by_model
        ],
    )


@router.get("/stats/user-activity", response_model=list[UserActivityEntry])
async def read_user_activity(
    ctx: StaffContext,
    days: WindowDays,
    order: UserActivityOrder = UserActivityOrder.SPEND,
    limit: int = Query(20, ge=1, le=100),
) -> list[UserActivityEntry]:
    """Return the window's spenders, ``SPEND`` heaviest first or
    ``RECENT`` latest first.

    "Active" means *spent* on both orderings, matching the dashboard's
    own tile — a login without usage costs nothing and doesn't belong on
    a credits view.

    A bare list, not a ``PaginatedResponse``: a ranking is a top-N by
    definition — paging into the tail is what the users list is for.
    """
    rows = await analytics.user_activity(ctx.db, days=days, limit=limit, order=order)
    return [
        UserActivityEntry(
            user_id=row.user_id,
            username=row.username,
            name=row.name,
            spend_credits=credits_from_micro(row.spend_micro),
            settled_turns=row.settled_turns,
            balance_credits=credits_from_micro(row.balance_micro),
            last_spend_at=row.last_spend_at,
        )
        for row in rows
    ]


@router.get("/stats/check-in-activity", response_model=list[CheckInActivityEntry])
async def read_check_in_activity(
    ctx: StaffContext,
    days: WindowDays,
    order: check_in.CheckInRankOrder = check_in.CheckInRankOrder.COUNT,
    limit: int = Query(20, ge=1, le=100),
) -> list[CheckInActivityEntry]:
    """Return the window's check-in ranking, ``COUNT`` by days claimed or
    ``RECENT`` by who came back most recently.

    Mirrors the spend ranking above, down to the ``order`` parameter.
    """
    rows = await check_in.user_activity(ctx.db, since=window_start(days), limit=limit, order=order)
    return [
        CheckInActivityEntry(
            user_id=row.user_id,
            name=row.name,
            email=row.email,
            check_ins=row.check_ins,
            streak_day=row.streak_day,
            last_check_in_at=row.last_check_in_at,
        )
        for row in rows
    ]


@router.get("/stats/check-ins", response_model=CheckInStatsResponse)
async def read_check_in_stats(ctx: StaffContext, days: WindowDays) -> CheckInStatsResponse:
    """Return check-in engagement for the window.

    Its own endpoint rather than a field on ``/stats/credits``: the
    aggregation belongs to :mod:`app.services.check_in`, and folding a
    non-ledger figure into the ledger's response would make that module
    answer for a table it does not own.
    """
    check_ins, users = await check_in.count_in_window(ctx.db, since=window_start(days))
    return CheckInStatsResponse(days=days, check_ins=check_ins, users=users)


@router.get("/stats/users", response_model=UserStatsResponse)
async def read_user_stats(ctx: StaffContext, days: WindowDays) -> UserStatsResponse:
    """Return how many accounts were created in the window — per day,
    per invite code, and in the window before it — and how many there
    are.

    Its own endpoint for the same reason the check-in one is: the counts
    come off the ``user`` table, which :mod:`app.services.user.stats`
    owns, and the ledger's response has no business carrying them.
    """
    since = window_start(days)
    new_users = await user_service.count_registered_since(ctx.db, since=since)
    previous_new_users = await user_service.count_registered_between(
        ctx.db, since=window_start(2 * days), until=since
    )
    daily = await user_service.daily_registered(ctx.db, since=since, days=days)
    total_users = await user_service.count_all(ctx.db)
    by_code = await user_service.registered_by_invite_code(ctx.db, since=since)
    return UserStatsResponse(
        days=days,
        new_users=new_users,
        previous_new_users=previous_new_users,
        daily=[
            DailyRegistrationPoint(day=point.day, count=point.users, invited=point.invited)
            for point in daily
        ],
        total_users=total_users,
        by_invite_code=[InviteCodeEntry(code=entry.code, users=entry.users) for entry in by_code],
    )


@router.get("/stats/active-users", response_model=ActiveUserStatsResponse)
async def read_active_user_stats(ctx: StaffContext, days: WindowDays) -> ActiveUserStatsResponse:
    """Return how many users sent a message in the window, and per day.

    Its own endpoint rather than a field on ``/stats/users``: a message is
    a turn, which :mod:`app.services.session.stats` owns.
    """
    since = window_start(days)
    active_users = await session_service.count_active_since(ctx.db, since=since)
    daily = await session_service.daily_active_users(ctx.db, since=since, days=days)
    return ActiveUserStatsResponse(
        days=days,
        active_users=active_users,
        daily=[DailyCountPoint(day=day, count=count) for day, count in daily],
    )


@router.get("/stats/sessions", response_model=SessionStatsResponse)
async def read_session_stats(ctx: StaffContext, days: WindowDays) -> SessionStatsResponse:
    """Return conversations opened in the window and who opened them.

    Its own endpoint for the same reason the check-in and user ones are:
    the counts come off ``session``, which
    :mod:`app.services.session.stats` owns — and that module, not this
    one, says what a conversation is.
    """
    sessions, users = await session_service.count_opened_since(ctx.db, since=window_start(days))
    return SessionStatsResponse(days=days, sessions=sessions, users=users)


@router.get("/stats/tokens", response_model=TokenStatsResponse)
async def read_token_stats(ctx: StaffContext, days: WindowDays) -> TokenStatsResponse:
    """Return tokens burned in the window.

    Its own endpoint for the same reason the check-in and user ones are:
    the counts come off ``session_turn``, which
    :mod:`app.services.session.stats` owns.
    """
    since = window_start(days)
    input_tokens, output_tokens = await session_service.count_tokens_since(ctx.db, since=since)
    daily = await session_service.daily_tokens(ctx.db, since=since, days=days)
    by_model = await session_service.tokens_by_model(ctx.db, since=since)
    return TokenStatsResponse(
        days=days,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        daily=[
            DailyTokensPoint(
                day=point.day,
                input_tokens=point.input_tokens,
                output_tokens=point.output_tokens,
            )
            for point in daily
        ],
        by_model=[
            ModelTokensEntry(model_id=entry.model_id, tokens=entry.tokens) for entry in by_model
        ],
    )


@router.get("/stats/user-tokens", response_model=list[UserTokenEntry])
async def read_user_tokens(
    ctx: StaffContext,
    days: WindowDays,
    order: session_service.TokenRankOrder = session_service.TokenRankOrder.TOKENS,
    limit: int = Query(20, ge=1, le=100),
) -> list[UserTokenEntry]:
    """Return the window's token ranking, ``TOKENS`` heaviest first or
    ``RECENT`` by who finished a turn last. A bare list for the reason
    the other rankings give: a top-N, not a page."""
    rows = await session_service.user_token_usage(
        ctx.db, since=window_start(days), limit=limit, order=order
    )
    return [
        UserTokenEntry(
            user_id=row.user_id,
            name=row.name,
            email=row.email,
            input_tokens=row.input_tokens,
            output_tokens=row.output_tokens,
            turns=row.turns,
            last_active_at=row.last_active_at,
        )
        for row in rows
    ]


@router.get("/stats/turns", response_model=TurnStatsResponse)
async def read_turn_stats(ctx: StaffContext, days: WindowDays) -> TurnStatsResponse:
    """Return how the window's finished turns ended, per day and, for
    the ones that did not complete, per reason."""
    since = window_start(days)
    daily = await session_service.daily_turn_outcomes(ctx.db, since=since, days=days)
    reasons = await session_service.turn_stop_reasons(ctx.db, since=since)
    return TurnStatsResponse(
        days=days,
        completed=sum(point.completed for point in daily),
        cancelled=sum(point.cancelled for point in daily),
        failed=sum(point.failed for point in daily),
        daily=[
            DailyTurnsPoint(
                day=point.day,
                completed=point.completed,
                cancelled=point.cancelled,
                failed=point.failed,
            )
            for point in daily
        ],
        by_reason=[StopReasonEntry(reason=entry.reason, turns=entry.turns) for entry in reasons],
    )


@router.get("/stats/turn-latency", response_model=TurnLatencyResponse)
async def read_turn_latency(ctx: StaffContext, days: WindowDays) -> TurnLatencyResponse:
    """Return the window's completed-turn duration percentiles, overall
    and per model."""
    since = window_start(days)
    overall = await session_service.turn_latency(ctx.db, since=since)
    by_model = await session_service.turn_latency_by_model(ctx.db, since=since)
    return TurnLatencyResponse(
        days=days,
        turns=overall.turns,
        p50_seconds=overall.p50_seconds,
        p95_seconds=overall.p95_seconds,
        by_model=[
            ModelLatencyEntry(
                model_id=entry.model_id,
                turns=entry.turns,
                p50_seconds=entry.p50_seconds,
                p95_seconds=entry.p95_seconds,
            )
            for entry in by_model
        ],
    )


@router.get("/stats/retention", response_model=RetentionStatsResponse)
async def read_retention_stats(ctx: StaffContext, days: WindowDays) -> RetentionStatsResponse:
    """Return the window's new-user cohort and how many of it came back.

    Off ``/stats/users`` for the reason ``/stats/active-users`` is: it is
    counted in messages, which the session domain owns.
    """
    retention = await session_service.new_user_retention(ctx.db, since=window_start(days))
    return RetentionStatsResponse(
        days=days,
        cohort_users=retention.cohort_users,
        activated_users=retention.activated_users,
        retained_users=retention.retained_users,
    )
