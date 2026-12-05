"""Reading and writing which mailboxes a session lets its agent read.

The mailbox counterpart of :mod:`app.services.session.connectors`, with the
same shape for the same reasons: creation sets the whole set
(:func:`replace`), the composer's switches move one mailbox at a time
(:func:`add` / :func:`remove`) so two tabs flipping different mailboxes do
not overwrite each other, and none of it commits.

Ownership is checked where a switch is written and again where it is spent:
the enqueue re-reads each mailbox by id and the user's id together.
"""

import uuid

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.session_mail_account import SessionMailAccount


async def configured_ids(db: AsyncSession, session_id: uuid.UUID) -> list[int]:
    """The ``mail_account`` ids this session has on, sorted so the response
    is deterministic."""
    rows = await db.execute(
        select(SessionMailAccount.mail_account_id)
        .where(SessionMailAccount.session_id == session_id)
        .order_by(SessionMailAccount.mail_account_id)
    )
    return list(rows.scalars())


async def replace(db: AsyncSession, session_id: uuid.UUID, mail_account_ids: list[int]) -> None:
    """Make ``mail_account_ids`` the session's whole set.

    Both statements are Core, so the delete provably precedes the insert:
    through the session the unit of work would order them, and a set that
    overlaps the old one would re-insert keys not yet deleted.

    Does not commit: the caller owns the transaction.
    """
    await db.execute(delete(SessionMailAccount).where(SessionMailAccount.session_id == session_id))
    if mail_account_ids:
        await db.execute(
            insert(SessionMailAccount),
            [
                {"session_id": session_id, "mail_account_id": account_id}
                for account_id in mail_account_ids
            ],
        )


async def add(db: AsyncSession, session_id: uuid.UUID, mail_account_id: int) -> None:
    """Switch one mailbox on. Idempotent: switching on what is already on
    is not an error, and a second tab that got there first must not make it
    one.

    Does not commit — the caller owns the transaction.
    """
    await db.execute(
        pg_insert(SessionMailAccount)
        .values(session_id=session_id, mail_account_id=mail_account_id)
        .on_conflict_do_nothing()
    )


async def remove(db: AsyncSession, session_id: uuid.UUID, mail_account_id: int) -> None:
    """Switch one mailbox off. Idempotent — a no-op when it was not on.

    Does not commit — the caller owns the transaction.
    """
    await db.execute(
        delete(SessionMailAccount).where(
            SessionMailAccount.session_id == session_id,
            SessionMailAccount.mail_account_id == mail_account_id,
        )
    )
