"""Aggregate reporting over the ``user`` table.

Its own module for the reason :func:`app.services.check_in.count_in_window`
is: the console's dashboard asks how many people arrived, and that is a
question about the account table, not about the ledger. Folding it into
``/stats/credits`` would make the credits module answer for a table it
does not own.
"""

from datetime import date, datetime
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.business_time import business_date, business_days
from app.models.invite_code import InviteCode
from app.models.invite_redemption import InviteRedemption
from app.models.user import User


async def count_registered_since(db: AsyncSession, *, since: datetime) -> int:
    """How many accounts were created since ``since``.

    Every account, whatever its status: a registration that later got
    disabled still happened, and a growth figure that quietly drops them
    would disagree with the invite redemptions that produced them.
    """
    return int(
        await db.scalar(select(func.count()).select_from(User).where(User.created_at >= since)) or 0
    )


async def count_registered_between(
    db: AsyncSession, *, since: datetime, until: datetime
) -> int | None:
    """How many accounts were created from ``since`` up to ``until``,
    or ``None`` when the oldest account is younger than ``since``:
    history that does not cover the range has no count for it, and a
    zero would read as a range in which nobody registered."""
    first = await db.scalar(select(func.min(User.created_at)))
    if first is None or first > since:
        return None
    return int(
        await db.scalar(
            select(func.count())
            .select_from(User)
            .where(User.created_at >= since, User.created_at < until)
        )
        or 0
    )


async def count_all(db: AsyncSession) -> int:
    """How many accounts exist right now.

    A position, not a flow — the one figure on the user table the
    dashboard shows without a window, the way the ledger shows the
    outstanding balance. Every status counts, for the reason
    :func:`count_registered_since` gives.
    """
    return int(await db.scalar(select(func.count()).select_from(User)) or 0)


class DailyRegistrations(NamedTuple):
    """Accounts created on one business day, and how many of them
    redeemed an invite code."""

    day: date
    users: int
    invited: int


async def daily_registered(
    db: AsyncSession, *, since: datetime, days: int
) -> list[DailyRegistrations]:
    """:func:`count_registered_since` per business day, oldest first, one
    per day of the window. An account redeems at most one code, so the
    outer join counts each account once."""
    day = business_date(User.created_at).label("day")
    rows = (
        await db.execute(
            select(
                day,
                func.count(User.id).label("users"),
                func.count(InviteRedemption.id).label("invited"),
            )
            .outerjoin(InviteRedemption, InviteRedemption.invitee_user_id == User.id)
            .where(User.created_at >= since)
            .group_by(day)
        )
    ).all()
    by_day = {row.day: (int(row.users), int(row.invited)) for row in rows}
    return [DailyRegistrations(d, *by_day.get(d, (0, 0))) for d in business_days(days)]


class InviteCodeRegistrations(NamedTuple):
    """Accounts created with one invite code. ``code`` is ``None`` for
    accounts that redeemed none: a code is not required to sign in, and
    one that lost its last use to a race is not recorded."""

    code: str | None
    users: int


async def registered_by_invite_code(
    db: AsyncSession, *, since: datetime
) -> list[InviteCodeRegistrations]:
    """:func:`count_registered_since` split by the code each account
    registered with, most used first. The counts add up to that figure:
    an account redeems at most one code, and one with none is the
    ``None`` row rather than left out."""
    users = func.count(User.id).label("users")
    rows = (
        await db.execute(
            select(InviteCode.code, users)
            .select_from(User)
            .outerjoin(InviteRedemption, InviteRedemption.invitee_user_id == User.id)
            .outerjoin(InviteCode, InviteCode.id == InviteRedemption.invite_code_id)
            .where(User.created_at >= since)
            .group_by(InviteCode.code)
            .order_by(users.desc(), InviteCode.code)
        )
    ).all()
    return [InviteCodeRegistrations(row.code, int(row.users)) for row in rows]
