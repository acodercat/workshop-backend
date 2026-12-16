"""Response models for the console dashboard.

Money on the wire is **whole credits** (int), same as every other
console surface; µ-credits stay an internal precision detail and the
conversion happens at the endpoint.
"""

from datetime import date, datetime

from pydantic import BaseModel

from app.models.session_turn import TerminationReason


class DailySpendPoint(BaseModel):
    """One business day of the spend series. Quiet days are present with
    zero rather than omitted, so the chart's x-axis is contiguous."""

    day: date
    spend_credits: int


class ModelSpendEntry(BaseModel):
    """Consumption attributed to one model over the window."""

    model_id: str
    spend_credits: int


class CreditsStatsResponse(BaseModel):
    """The dashboard's tiles, chart series and model split for one
    window.

    ``spend`` counts settled turn charges only — see
    :mod:`app.services.credits.analytics` for why that is the honest
    definition. ``outstanding_credits`` is the one figure that is *not*
    windowed: it is the prepaid liability across all users right now.
    """

    days: int
    spend_credits: int
    granted_credits: int
    granted_free_credits: int
    clawed_back_credits: int
    active_users: int
    settled_turns: int
    outstanding_credits: int
    daily: list[DailySpendPoint]
    by_model: list[ModelSpendEntry]


class UserActivityEntry(BaseModel):
    """One user's consumption over the window — the row shape behind
    both the spend leaderboard and the recently-active list."""

    user_id: int
    username: str
    name: str
    spend_credits: int
    settled_turns: int
    balance_credits: int
    last_spend_at: datetime


class CheckInStatsResponse(BaseModel):
    """Daily-check-in engagement for the window.

    Counted from the ``check_in`` table rather than its ``CHECKIN``
    ledger rows: the reward is configurable and could be switched off
    without the habit changing, so the habit gets its own source of
    truth.
    """

    days: int
    check_ins: int
    users: int


class DailyCountPoint(BaseModel):
    """One business day of a head count; a quiet day is zero, not
    missing."""

    day: date
    count: int


class DailyRegistrationPoint(DailyCountPoint):
    """One business day of new accounts; ``invited`` of them redeemed an
    invite code."""

    invited: int


class InviteCodeEntry(BaseModel):
    """New accounts that registered with one invite code. ``code`` is
    ``None`` for accounts that redeemed none."""

    code: str | None
    users: int


class UserStatsResponse(BaseModel):
    """New accounts for the window, and how many accounts there are.

    Its own response for the reason :class:`CheckInStatsResponse` is: the
    counts come off the ``user`` table, and the ledger's response has no
    business carrying them. ``total_users`` is the one that is *not*
    windowed — a position, like ``outstanding_credits`` on the credits
    response — and rides along for the same reason: the caller that asks
    for the flow wants the level beside it.

    ``previous_new_users`` is the window of the same length before this
    one, for the change between them; ``None`` when history does not
    reach back that far.
    """

    days: int
    new_users: int
    previous_new_users: int | None
    daily: list[DailyRegistrationPoint]
    total_users: int
    by_invite_code: list[InviteCodeEntry]


class SessionStatsResponse(BaseModel):
    """Conversations opened in the window and the distinct users who
    opened them.

    A conversation is a session with at least one turn, cut on the
    session's ``created_at`` — see
    :func:`app.services.session.stats.count_opened_since`. ``users``
    counts distinct owners and skips a NULL one rather than counting it
    as a person.
    """

    days: int
    sessions: int
    users: int


class DailyTokensPoint(BaseModel):
    """One business day of the token series; a quiet day is zero, not
    missing."""

    day: date
    input_tokens: int
    output_tokens: int


class ModelTokensEntry(BaseModel):
    """Tokens one model ran over the window."""

    model_id: str
    tokens: int


class TokenStatsResponse(BaseModel):
    """Tokens measured on turns that terminated in the window.

    Its own response for the same reason, one table further out: the
    counts live on ``session_turn``. Split rather than totalled — a
    window that moved on input is a context-length story and one that
    moved on output is a generation-length story, and the caller can add
    them when it only wants the size.
    """

    days: int
    input_tokens: int
    output_tokens: int
    daily: list[DailyTokensPoint]
    by_model: list[ModelTokensEntry]


class ActiveUserStatsResponse(BaseModel):
    """Users who sent a message in the window, and per day.

    Counted off ``session_turn`` — one turn is one message — so
    :mod:`app.services.session.stats` answers it, not the user table.
    """

    days: int
    active_users: int
    daily: list[DailyCountPoint]


class UserTokenEntry(BaseModel):
    """One user's token consumption over the window — the row behind
    both orderings of the token ranking."""

    user_id: int
    name: str
    email: str | None
    input_tokens: int
    output_tokens: int
    turns: int
    last_active_at: datetime


class DailyTurnsPoint(BaseModel):
    """One business day of finished turns; a quiet day is zero, not
    missing."""

    day: date
    completed: int
    cancelled: int
    failed: int


class StopReasonEntry(BaseModel):
    """Turns that failed or were cancelled for one reason. ``None`` on
    turns that predate the column."""

    reason: TerminationReason | None
    turns: int


class TurnStatsResponse(BaseModel):
    """How the window's finished turns ended.

    Cut on ``terminated_at``: an outcome is known when the turn ends.
    The totals are the daily series summed, which covers the window.
    """

    days: int
    completed: int
    cancelled: int
    failed: int
    daily: list[DailyTurnsPoint]
    by_reason: list[StopReasonEntry]


class ModelLatencyEntry(BaseModel):
    """Turn duration for one model."""

    model_id: str
    turns: int
    p50_seconds: float | None
    p95_seconds: float | None


class TurnLatencyResponse(BaseModel):
    """How long completed turns took, from send to finish, queueing
    included. Percentiles are ``None`` when nothing completed."""

    days: int
    turns: int
    p50_seconds: float | None
    p95_seconds: float | None
    by_model: list[ModelLatencyEntry]


class RetentionStatsResponse(BaseModel):
    """Users who signed up in the window at least two weeks ago, and how
    many of them sent a message in their first week and in their second.
    """

    days: int
    cohort_users: int
    activated_users: int
    retained_users: int


class CheckInActivityEntry(BaseModel):
    """One user's check-in habit over the window.

    ``streak_day`` comes from the user's most recent check-in — a running
    count the claim computes — so it reads as the streak they are *on*,
    not the best one they managed inside the window.
    """

    user_id: int
    name: str
    email: str | None
    check_ins: int
    streak_day: int
    last_check_in_at: datetime
