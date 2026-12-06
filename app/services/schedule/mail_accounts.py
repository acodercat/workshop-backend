"""Reading and writing which mailboxes a scheduled task's sessions read.

The mailbox counterpart of :mod:`app.services.schedule.connectors`, with the
same shape for the same reasons: the endpoints show and edit the set as a
whole, the dispatcher spends it when the task fires, and none of it commits.

Ownership is checked where the set is written
(:func:`app.services.mail.accounts.require_owned`) and again where it is
spent: each firing switches these mailboxes on in a new session, whose
enqueue re-reads each by id and the user's id together.
"""

from collections.abc import Sequence

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schedule_mail_account import ScheduleMailAccount


async def configured_ids(db: AsyncSession, schedule_id: int) -> list[int]:
    """The ``mail_account`` ids this schedule has on, sorted so the response
    is deterministic."""
    rows = await db.execute(
        select(ScheduleMailAccount.mail_account_id)
        .where(ScheduleMailAccount.schedule_id == schedule_id)
        .order_by(ScheduleMailAccount.mail_account_id)
    )
    return list(rows.scalars())


async def configured_ids_by_schedule(
    db: AsyncSession, schedule_ids: Sequence[int]
) -> dict[int, list[int]]:
    """:func:`configured_ids` for many schedules, in one round trip. Those
    with none are absent; callers read through ``.get(id, [])``."""
    if not schedule_ids:
        return {}
    rows = await db.execute(
        select(ScheduleMailAccount.schedule_id, ScheduleMailAccount.mail_account_id)
        .where(ScheduleMailAccount.schedule_id.in_(schedule_ids))
        .order_by(ScheduleMailAccount.schedule_id, ScheduleMailAccount.mail_account_id)
    )
    by_schedule: dict[int, list[int]] = {}
    for schedule_id, mail_account_id in rows:
        by_schedule.setdefault(schedule_id, []).append(mail_account_id)
    return by_schedule


async def replace(db: AsyncSession, schedule_id: int, mail_account_ids: list[int]) -> None:
    """Make ``mail_account_ids`` the schedule's whole set.

    Both statements are Core, so the delete provably precedes the insert:
    through the session the unit of work would order them, and a set that
    overlaps the old one would re-insert keys not yet deleted.

    Does not commit: the caller owns the transaction.
    """
    await db.execute(
        delete(ScheduleMailAccount).where(ScheduleMailAccount.schedule_id == schedule_id)
    )
    if mail_account_ids:
        await db.execute(
            insert(ScheduleMailAccount),
            [
                {"schedule_id": schedule_id, "mail_account_id": account_id}
                for account_id in mail_account_ids
            ],
        )
