"""Aggregate reporting over ``session`` and ``session_turn``.

Its own module for the reason :func:`app.services.check_in.count_in_window`
and :func:`app.services.user.stats.count_registered_since` are: tokens
are measured on the turn and conversations on the session, not on the
ledger, and folding a non-ledger figure into ``/stats/credits`` would
make the credits module answer for a table it does not own.

What a turn *produced* — its tokens, how it ended, how long it took —
is cut on ``terminated_at``: those are written when it reaches a
terminal, so that is the moment they belong to. What a *user did* —
sending a message, for the active and retention counts — is cut on
``created_at``, the moment they did it. ``updated_at`` is never used:
lease heartbeats bump it, and a long turn would drift into whichever
window last touched it.
"""

import uuid
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import NamedTuple

from sqlalchemy import ColumnElement, ScalarSelect, Select, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.business_time import business_date, business_days
from app.models.session import Session
from app.models.session_turn import SessionTurn, SessionTurnStatus, TerminationReason
from app.models.user import User


class TurnUsage(NamedTuple):
    """What one session ran up: turns taken, tokens measured."""

    turn_count: int
    total_tokens: int


NO_TURN_USAGE = TurnUsage(turn_count=0, total_tokens=0)
"""Default for a session absent from :func:`per_session_usage`.

A session with no turns has no row in the grouped result, and every
caller renders a full page — so the miss is expected, not exceptional.
"""


async def count_tokens_since(db: AsyncSession, *, since: datetime) -> tuple[int, int]:
    """``(input, output)`` tokens measured on turns terminated since ``since``.

    The two columns are coalesced separately rather than summed and then
    coalesced: ``sum(input + output)`` is NULL for the whole set the
    moment one row has a NULL half, which would discard the measured half
    with it. Both stay NULL when a turn ended without measuring anything
    (a worker crash, a pre-V2 row), and a turn that measured nothing
    contributes nothing rather than skewing the total.
    """
    row = (
        await db.execute(
            select(
                func.coalesce(func.sum(SessionTurn.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(SessionTurn.output_tokens), 0).label("output_tokens"),
            ).where(SessionTurn.terminated_at >= since)
        )
    ).one()
    return int(row.input_tokens), int(row.output_tokens)


class DailyTokens(NamedTuple):
    """One business day of the token series."""

    day: date
    input_tokens: int
    output_tokens: int


class ModelTokens(NamedTuple):
    """Tokens measured on the turns one model ran."""

    model_id: str
    tokens: int


async def daily_tokens(db: AsyncSession, *, since: datetime, days: int) -> list[DailyTokens]:
    """Tokens per business day, cut on ``terminated_at`` like the total,
    and gap-filled so a quiet day reads as zero rather than a hole."""
    day = business_date(SessionTurn.terminated_at).label("day")
    rows = (
        await db.execute(
            select(
                day,
                func.coalesce(func.sum(SessionTurn.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(SessionTurn.output_tokens), 0).label("output_tokens"),
            )
            .where(SessionTurn.terminated_at >= since)
            .group_by(day)
        )
    ).all()
    by_day = {row.day: (int(row.input_tokens), int(row.output_tokens)) for row in rows}
    return [DailyTokens(d, *by_day.get(d, (0, 0))) for d in business_days(days)]


async def tokens_by_model(db: AsyncSession, *, since: datetime) -> list[ModelTokens]:
    """Tokens since ``since`` grouped by the model that ran them, largest
    first. ``model_id`` lives on the session and never changes, so the
    join attributes every turn to exactly one model."""
    tokens = (
        func.coalesce(func.sum(SessionTurn.input_tokens), 0)
        + func.coalesce(func.sum(SessionTurn.output_tokens), 0)
    ).label("tokens")
    rows = (
        await db.execute(
            select(Session.model_id, tokens)
            .join(Session, Session.id == SessionTurn.session_id)
            .where(SessionTurn.terminated_at >= since)
            .group_by(Session.model_id)
            .having(tokens > 0)
            .order_by(tokens.desc())
        )
    ).all()
    return [ModelTokens(row.model_id, int(row.tokens)) for row in rows]


def active_users_query(*, since: datetime) -> Select[tuple[int]]:
    """The statement behind :func:`count_active_since`, built apart so a
    test can read the SQL."""
    return (
        select(func.count(func.distinct(Session.user_id)))
        .select_from(SessionTurn)
        .join(Session, Session.id == SessionTurn.session_id)
        .where(SessionTurn.created_at >= since)
    )


async def count_active_since(db: AsyncSession, *, since: datetime) -> int:
    """Distinct users who sent a message since ``since``.

    Active means *sent a message*: one turn is one message, cut on its
    ``created_at`` — the moment the user acted, not when the answer
    finished. Signing in and reading costs nothing and says little.
    """
    return int(await db.scalar(active_users_query(since=since)) or 0)


async def daily_active_users(
    db: AsyncSession, *, since: datetime, days: int
) -> list[tuple[date, int]]:
    """:func:`count_active_since` per business day, as ``(day, count)``
    pairs, oldest first, one per day of the window."""
    day = business_date(SessionTurn.created_at).label("day")
    rows = (
        await db.execute(
            select(day, func.count(func.distinct(Session.user_id)).label("users"))
            .join(Session, Session.id == SessionTurn.session_id)
            .where(SessionTurn.created_at >= since)
            .group_by(day)
        )
    ).all()
    by_day = {row.day: int(row.users) for row in rows}
    return [(d, by_day.get(d, 0)) for d in business_days(days)]


class TokenRankOrder(StrEnum):
    """How to rank the per-user token aggregate: by volume, or by who
    finished a turn last. One grouping sorted two ways, as the check-in
    ranking is."""

    TOKENS = "tokens"
    RECENT = "recent"


class UserTokenUsage(NamedTuple):
    """One user's token consumption over the window."""

    user_id: int
    name: str
    email: str | None
    input_tokens: int
    output_tokens: int
    turns: int
    last_active_at: datetime


async def user_token_usage(
    db: AsyncSession, *, since: datetime, limit: int, order: TokenRankOrder
) -> list[UserTokenUsage]:
    """Per-user tokens over turns terminated since ``since``, ranked by
    ``order``. Cut on ``terminated_at`` like the total, so the ranking's
    rows add up to the tile above it."""
    input_tokens = func.coalesce(func.sum(SessionTurn.input_tokens), 0).label("input_tokens")
    output_tokens = func.coalesce(func.sum(SessionTurn.output_tokens), 0).label("output_tokens")
    last_active_at = func.max(SessionTurn.terminated_at).label("last_active_at")
    order_by = (
        [(input_tokens + output_tokens).desc(), last_active_at.desc()]
        if order is TokenRankOrder.TOKENS
        else [last_active_at.desc()]
    )
    rows = (
        await db.execute(
            select(
                User.id,
                User.name,
                User.email,
                input_tokens,
                output_tokens,
                func.count().label("turns"),
                last_active_at,
            )
            .select_from(SessionTurn)
            .join(Session, Session.id == SessionTurn.session_id)
            .join(User, User.id == Session.user_id)
            .where(SessionTurn.terminated_at >= since)
            .group_by(User.id, User.name, User.email)
            .order_by(*order_by)
            .limit(limit)
        )
    ).all()
    return [
        UserTokenUsage(
            user_id=row.id,
            name=row.name,
            email=row.email,
            input_tokens=int(row.input_tokens),
            output_tokens=int(row.output_tokens),
            turns=int(row.turns),
            last_active_at=row.last_active_at,
        )
        for row in rows
    ]


class DailyTurnOutcomes(NamedTuple):
    """One business day of finished turns, by how they ended."""

    day: date
    completed: int
    cancelled: int
    failed: int


async def daily_turn_outcomes(
    db: AsyncSession, *, since: datetime, days: int
) -> list[DailyTurnOutcomes]:
    """Finished turns per business day, split by terminal status.

    Cut on ``terminated_at`` like the tokens: a turn's outcome is known
    when it ends. Gap-filled, so the days sum to the window."""
    day = business_date(SessionTurn.terminated_at).label("day")
    rows = (
        await db.execute(
            select(
                day,
                func.count()
                .filter(SessionTurn.status == SessionTurnStatus.COMPLETE)
                .label("completed"),
                func.count()
                .filter(SessionTurn.status == SessionTurnStatus.CANCELLED)
                .label("cancelled"),
                func.count().filter(SessionTurn.status == SessionTurnStatus.FAILED).label("failed"),
            )
            .where(SessionTurn.terminated_at >= since)
            .group_by(day)
        )
    ).all()
    by_day = {row.day: (int(row.completed), int(row.cancelled), int(row.failed)) for row in rows}
    return [DailyTurnOutcomes(d, *by_day.get(d, (0, 0, 0))) for d in business_days(days)]


class StopReasonCount(NamedTuple):
    """Turns that did not complete, for one reason. ``reason`` is
    ``None`` on rows that predate the column."""

    reason: TerminationReason | None
    turns: int


async def turn_stop_reasons(db: AsyncSession, *, since: datetime) -> list[StopReasonCount]:
    """Why the window's failed and cancelled turns ended, most common
    first. A completed turn has one reason and says nothing here."""
    turns = func.count().label("turns")
    rows = (
        await db.execute(
            select(SessionTurn.termination_reason, turns)
            .where(
                SessionTurn.terminated_at >= since,
                SessionTurn.status != SessionTurnStatus.COMPLETE,
            )
            .group_by(SessionTurn.termination_reason)
            .order_by(turns.desc(), SessionTurn.termination_reason)
        )
    ).all()
    return [StopReasonCount(row.termination_reason, int(row.turns)) for row in rows]


class TurnLatency(NamedTuple):
    """How long completed turns took, send to finish. The percentiles
    are ``None`` when no turn completed."""

    turns: int
    p50_seconds: float | None
    p95_seconds: float | None


class ModelLatency(NamedTuple):
    """:class:`TurnLatency` for one model."""

    model_id: str
    turns: int
    p50_seconds: float | None
    p95_seconds: float | None


def turn_latency_query(*, since: datetime) -> Select[tuple[int, float | None, float | None]]:
    """Percentiles of completed turns' duration since ``since``, built
    apart so a test can read the SQL and the per-model split can group
    the same columns.

    Measured from ``created_at`` — when the user sent it — so queueing
    counts: that wait is part of what the user sat through. Completed
    turns only; a timeout or a crash is not a speed.
    """
    seconds = func.extract("epoch", SessionTurn.terminated_at - SessionTurn.created_at)
    return (
        select(
            func.count().label("turns"),
            func.percentile_cont(0.5).within_group(seconds).label("p50_seconds"),
            func.percentile_cont(0.95).within_group(seconds).label("p95_seconds"),
        )
        .select_from(SessionTurn)
        .where(
            SessionTurn.terminated_at >= since,
            SessionTurn.status == SessionTurnStatus.COMPLETE,
        )
    )


async def turn_latency(db: AsyncSession, *, since: datetime) -> TurnLatency:
    """:func:`turn_latency_query` over every model at once. Its own
    query, since percentiles of the parts do not add up to the whole."""
    row = (await db.execute(turn_latency_query(since=since))).one()
    return TurnLatency(int(row.turns), row.p50_seconds, row.p95_seconds)


async def turn_latency_by_model(db: AsyncSession, *, since: datetime) -> list[ModelLatency]:
    """:func:`turn_latency_query` per model, busiest first."""
    query = turn_latency_query(since=since)
    rows = (
        await db.execute(
            query.add_columns(Session.model_id)
            .join(Session, Session.id == SessionTurn.session_id)
            .group_by(Session.model_id)
            .order_by(query.selected_columns.turns.desc(), Session.model_id)
        )
    ).all()
    return [
        ModelLatency(row.model_id, int(row.turns), row.p50_seconds, row.p95_seconds) for row in rows
    ]


# A new user is judged on two consecutive weeks from the moment they
# signed up: the first says whether they started, the second whether
# they came back.
_WEEK = timedelta(days=7)


class NewUserRetention(NamedTuple):
    """One cohort of new users, followed through their first two weeks."""

    cohort_users: int
    activated_users: int
    retained_users: int


def _sent_message_between(start: timedelta, end: timedelta) -> ColumnElement[bool]:
    """Whether the user sent a message in ``[created_at + start,
    created_at + end)`` — offsets from their own sign-up, so every user
    is measured over the same stretch of their life on the platform."""
    return exists().where(
        Session.id == SessionTurn.session_id,
        Session.user_id == User.id,
        SessionTurn.created_at >= User.created_at + start,
        SessionTurn.created_at < User.created_at + end,
    )


def new_user_retention_query(*, since: datetime) -> Select[tuple[int, int, int]]:
    """The statement behind :func:`new_user_retention`, built apart so a
    test can read the SQL."""
    return select(
        func.count().label("cohort_users"),
        func.count().filter(_sent_message_between(timedelta(0), _WEEK)).label("activated_users"),
        func.count().filter(_sent_message_between(_WEEK, 2 * _WEEK)).label("retained_users"),
    ).where(User.created_at >= since, User.created_at <= func.now() - 2 * _WEEK)


async def new_user_retention(db: AsyncSession, *, since: datetime) -> NewUserRetention:
    """Users who signed up since ``since`` and have been here two full
    weeks: how many sent a message in their first week (activated), and
    how many sent one in their second (retained).

    The cohort stops two weeks short of now, so nobody is counted as
    lost before their second week is over; a 30-day window therefore
    follows the users who signed up 14 to 30 days ago.
    """
    row = (await db.execute(new_user_retention_query(since=since))).one()
    return NewUserRetention(
        int(row.cohort_users), int(row.activated_users), int(row.retained_users)
    )


async def per_session_usage(
    db: AsyncSession, session_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, TurnUsage]:
    """Turns run and tokens burned per session, in one grouped query.

    One query for a whole page rather than one per row, and its own query
    rather than a join onto the session page: the caller stitches the
    answer onto its rows by id.

    The two token columns are coalesced **separately** for the reason
    :func:`count_tokens_since` gives, with one addition that only
    matters per session: they are NULL until a turn reaches a terminal
    that measured usage, so a turn still running counts toward
    ``turn_count`` and contributes no tokens — the honest reading of a
    measurement that has not happened.
    """
    if not session_ids:
        return {}
    total_tokens = func.coalesce(func.sum(SessionTurn.input_tokens), 0) + func.coalesce(
        func.sum(SessionTurn.output_tokens), 0
    )
    rows = (
        await db.execute(
            select(
                SessionTurn.session_id,
                func.count().label("turn_count"),
                total_tokens.label("total_tokens"),
            )
            .where(SessionTurn.session_id.in_(session_ids))
            .group_by(SessionTurn.session_id)
        )
    ).all()
    return {
        row.session_id: TurnUsage(
            turn_count=int(row.turn_count), total_tokens=int(row.total_tokens)
        )
        for row in rows
    }


async def total_tokens_by_user(db: AsyncSession, user_ids: Sequence[int]) -> dict[int, int]:
    """Every token each user has used, over all their sessions, in one
    grouped query for a page of users. A user with no turns is absent.

    Deleted sessions count: what was used stays used. So the session
    side is not served by ``ix_session_user_id_updated_at``, which is
    partial on live sessions; the turns are, by ``ix_session_turn_session_id``.
    """
    if not user_ids:
        return {}
    total_tokens = func.coalesce(func.sum(SessionTurn.input_tokens), 0) + func.coalesce(
        func.sum(SessionTurn.output_tokens), 0
    )
    rows = (
        await db.execute(
            select(Session.user_id, total_tokens.label("total_tokens"))
            .join(SessionTurn, SessionTurn.session_id == Session.id)
            .where(Session.user_id.in_(user_ids))
            .group_by(Session.user_id)
        )
    ).all()
    return {row.user_id: int(row.total_tokens) for row in rows}


class ConversationCounts(NamedTuple):
    sessions: int
    turns: int


async def conversation_counts(db: AsyncSession, user_id: int) -> ConversationCounts:
    """How many sessions one user has, and how many turns they ran.

    Every session counts, one never sent a message and a deleted one
    included, so the number is the total of the user's session list (the
    console's ``GET /sessions?user_id=``), which shows the same rows.
    """
    row = (
        await db.execute(
            select(
                func.count(func.distinct(Session.id)).label("sessions"),
                func.count(SessionTurn.id).label("turns"),
            )
            .outerjoin(SessionTurn, SessionTurn.session_id == Session.id)
            .where(Session.user_id == user_id)
        )
    ).one()
    return ConversationCounts(sessions=int(row.sessions), turns=int(row.turns))


def last_termination_reason() -> ScalarSelect[TerminationReason | None]:
    """Why a session's most recent turn ended — a subquery correlated to
    ``session.id``, for a query over sessions to select.

    The *latest* turn, because it is the one that set ``session.status``: a
    list showing 已失败 beside some earlier turn's reason would explain the
    wrong failure. ``None`` while that turn is still running, and for a
    session that has run none. Served by ``ix_session_turn_session_id``.
    """
    return (
        select(SessionTurn.termination_reason)
        .where(SessionTurn.session_id == Session.id)
        .order_by(SessionTurn.id.desc())
        .limit(1)
        .correlate(Session)
        .scalar_subquery()
    )


def _conversations_opened_since(since: datetime) -> tuple[ColumnElement[bool], ...]:
    """What a conversation is, for every count that asks.

    A session opened since ``since`` that somebody actually spoke in. The
    client creates the row before the first message goes out, so a first
    send that fails (no credits, a rejected upload) leaves a turnless
    shell behind — and the sibling rankings count things that happened,
    not attempts. Cut on ``created_at``: the question is "how many
    conversations were started", and one opened in the window and still
    going counts. (The session *list* cuts on ``updated_at`` — it shows
    and sorts by last activity.) Soft-deleted sessions count too, as they
    do on the platform-wide list — deleted is not the same as never
    happened.

    Its own function so the decision reads once, and so a second count
    over sessions — per model, say — starts from the same definition
    rather than drifting into its own.
    """
    return (
        Session.created_at >= since,
        exists().where(SessionTurn.session_id == Session.id),
    )


def opened_sessions_query(*, since: datetime) -> Select[tuple[int, int]]:
    """The statement behind :func:`count_opened_since`, built apart so a
    test can compile it and read the SQL rather than the source."""
    return select(
        func.count().label("sessions"),
        func.count(func.distinct(Session.user_id)).label("users"),
    ).where(*_conversations_opened_since(since))


async def count_opened_since(db: AsyncSession, *, since: datetime) -> tuple[int, int]:
    """``(conversations, distinct users)`` opened since ``since``.

    No join onto ``user``: this counts conversations, and who owns one is
    not part of the question. ``users`` is ``COUNT(DISTINCT user_id)``,
    which skips a NULL owner rather than counting it as a person —
    ``session.user_id`` is ``ON DELETE CASCADE``, so an ownerless row is
    not expected, and this is written not to lie if one appears.
    """
    row = (await db.execute(opened_sessions_query(since=since))).one()
    return int(row.sessions), int(row.users)
