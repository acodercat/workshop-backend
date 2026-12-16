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
from sqlalchemy.orm import aliased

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


async def count_all(db: AsyncSession) -> int:
    """How many accounts exist right now.

    A position, not a flow — the one figure on the user table the
    dashboard shows without a window, the way the ledger shows the
    outstanding balance. Every status counts, for the reason
    :func:`count_registered_since` gives.
    """
    return int(await db.scalar(select(func.count()).select_from(User)) or 0)


async def daily_registered(
    db: AsyncSession, *, since: datetime, days: int
) -> list[tuple[date, int]]:
    """:func:`count_registered_since` per business day, as ``(day, count)``
    pairs, oldest first, one per day of the window."""
    day = business_date(User.created_at).label("day")
    rows = (
        await db.execute(
            select(day, func.count().label("users")).where(User.created_at >= since).group_by(day)
        )
    ).all()
    by_day = {row.day: int(row.users) for row in rows}
    return [(d, by_day.get(d, 0)) for d in business_days(days)]


class InviteCodeRegistrations(NamedTuple):
    """Accounts created with one invite code. ``code`` is ``None`` for
    accounts that redeemed none: a code is not required to sign in, and
    one that lost its last use to a race is not recorded. ``referrer``
    is ``None`` for an operator's code, which has no owner."""

    code: str | None
    referrer: str | None
    users: int


async def registered_by_invite_code(
    db: AsyncSession, *, since: datetime
) -> list[InviteCodeRegistrations]:
    """:func:`count_registered_since` split by the code each account
    registered with, most used first. The counts add up to that figure:
    an account redeems at most one code, and one with none is the
    ``None`` row rather than left out."""
    referrer = aliased(User)
    users = func.count(User.id).label("users")
    rows = (
        await db.execute(
            select(InviteCode.code, referrer.name.label("referrer"), users)
            .select_from(User)
            .outerjoin(InviteRedemption, InviteRedemption.invitee_user_id == User.id)
            .outerjoin(InviteCode, InviteCode.id == InviteRedemption.invite_code_id)
            .outerjoin(referrer, referrer.id == InviteCode.owner_user_id)
            .where(User.created_at >= since)
            .group_by(InviteCode.code, referrer.name)
            .order_by(users.desc(), InviteCode.code)
        )
    ).all()
    return [InviteCodeRegistrations(row.code, row.referrer, int(row.users)) for row in rows]
