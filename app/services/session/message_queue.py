"""The messages waiting in a session's queue, and how one goes out.

A message sent while a turn runs waits as a ``queued_message`` row (see
:mod:`app.models.queued_message`). This module holds the rules about the
queue that are more than a query: which rows are still waiting, what
sending one on means, what steering the running turn with one means, and
when a finished turn is waiting on the user rather than on the queue.
Adding, reordering and deleting are plain row edits and live with the
endpoints.

Not to be confused with :func:`~app.services.session.enqueue.queue_user_message`,
which hands a message to the *worker's* queue as a turn. A queued message
is one step before that: it waits for the session, then takes that same
call.
"""

from typing import Any
from uuid import UUID

import redis.asyncio as aioredis
from sqlalchemy import ColumnElement, and_, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import SessionIdleError, TeamSkillConflictError
from app.models.message import Message, MessageRole
from app.models.queued_message import QueuedMessage
from app.models.session import Session, SessionStatus
from app.models.session_turn import OPEN_TURN_STATUSES, SessionTurn, SessionTurnStatus
from app.schemas.session import FileRef, SkillPick, TeamSkillPick
from app.services.session.enqueue import (
    filter_invokable_skills,
    queue_user_message,
)
from app.services.session.files import assert_files_owned_by, assert_team_file_refs

# The tool a turn ends on when the agent asks the user something. Its name
# is axon's; nothing else here knows the tool.
_ASK_USER_TOOL = "ask_user"


def waiting() -> ColumnElement[bool]:
    """Whether a queued message is waiting: not taken by a turn that is still
    running. A message the turn it was steered into took is in flight while
    that turn runs; the turn's terminal write deletes it with the record
    that holds it, and a turn that ended without that write — a sweep failed
    it — leaves it waiting again, with nothing to undo."""
    return ~and_(
        QueuedMessage.steer_taken,
        exists().where(
            SessionTurn.id == QueuedMessage.steer_turn_id,
            SessionTurn.status == SessionTurnStatus.RUNNING,
        ),
    )


async def list_queued_messages(db: AsyncSession, session_id: UUID) -> list[QueuedMessage]:
    """The session's waiting messages, in the order they go out."""
    rows = await db.execute(
        select(QueuedMessage)
        .where(QueuedMessage.session_id == session_id, waiting())
        .order_by(QueuedMessage.position, QueuedMessage.id)
    )
    return list(rows.scalars().all())


async def hold_queue(db: AsyncSession, session_id: UUID) -> None:
    """Hold the session's queue until its next turn starts: the owner
    stopped the running turn, and a stop is not followed by the next
    message going out on its own. The caller holds the session's row lock,
    as the dispatcher does to send, and commits.

    Held whatever the turn then ends as — a stop that lands as the answer
    finishes leaves the turn ``COMPLETE``, which alone would move the queue
    on. Every message is stamped, not the head: the head may be one the
    turn was steered with, deleted when the turn records it."""
    await db.execute(
        update(QueuedMessage)
        .where(QueuedMessage.session_id == session_id)
        .values(held_at=func.now())
    )


def queue_is_moving(session: Session, queue: list[QueuedMessage]) -> bool:
    """Whether ``queue`` is about to go out with no one doing anything: its
    session's last turn completed and nothing holds it. The dispatcher may
    still find that turn asked a question, and hold it then.

    The same condition the dispatcher selects sessions by, so a message the
    owner sends meanwhile can join the queue rather than overtake it."""
    return (
        session.status is SessionStatus.COMPLETE
        and bool(queue)
        and all(queued.held_at is None for queued in queue)
    )


def _picks(queued: QueuedMessage) -> list[SkillPick]:
    return [
        item if isinstance(item, str) else TeamSkillPick.model_validate(item)
        for item in queued.skills
    ]


async def dispatch_queued_message(
    db: AsyncSession,
    redis: aioredis.Redis,
    session: Session,
    queued: QueuedMessage,
) -> None:
    """Send ``queued`` on as the session's next turn.

    The one way a waiting message goes out, for the background dispatcher
    and the owner's "send now" alike: through ``queue_user_message``, so it
    is refused, billed and run exactly as a message sent by hand at this
    moment would be. Nothing here commits. ``queue_user_message`` does, and
    the row's removal rides that commit — the message leaves the queue iff
    its turn exists. On a refusal the caller rolls back and the row stays.
    It goes out under the thinking effort and in the locale it was queued
    under.
    """
    await db.delete(queued)
    await queue_user_message(
        db,
        redis,
        session,
        content=queued.content,
        files=[FileRef.model_validate(file) for file in queued.files],
        skills=_picks(queued),
        timezone=queued.timezone,
        thinking_effort=queued.thinking_effort,
        locale=queued.locale,
    )


async def steer_open_turn(db: AsyncSession, session: Session, queued: QueuedMessage) -> None:
    """Steer the session's open turn with ``queued``: mark it for that turn
    to take, before the agent's next model call, and commit. Raises
    :class:`SessionIdleError` when no turn is open: there is nothing to
    steer, and the queue sends the message on as it is.

    What ``queue_user_message`` would do for its skills is done here: a
    message the worker takes into a running turn passes through no such
    call. They are resolved and snapshotted (``skill_snapshots``), for the
    worker to load — again without harm if the turn ends first and the
    message goes out as a turn of its own after all. Files already bound
    at queue time still need a fresh access check. ``queued`` comes back with ``steer``
    read, under the lock.
    """
    open_turn_id = (
        await db.execute(
            select(SessionTurn.id).where(
                SessionTurn.session_id == session.id,
                SessionTurn.status.in_(OPEN_TURN_STATUSES),
            )
        )
    ).scalar_one_or_none()
    if open_turn_id is None:
        raise SessionIdleError("No open turn to steer.")
    if queued.files:
        files = [FileRef.model_validate(item) for item in queued.files]
        await assert_team_file_refs(db, session.user_id, files)
        await assert_files_owned_by(
            db, user_id=session.user_id, file_keys=[f.file_key for f in files]
        )
    snapshots = await filter_invokable_skills(db, session.user_id, _picks(queued))
    if snapshots:
        # The running agent has one bundle per command, including picks made
        # by earlier steers. A conflicting message can still run next turn.
        additions = {item["name"]: item for item in snapshots}
        groups = await db.scalars(
            select(SessionTurn.skills)
            .where(SessionTurn.id == open_turn_id)
            .union_all(
                select(QueuedMessage.skill_snapshots).where(
                    QueuedMessage.steer_turn_id == open_turn_id
                )
            )
        )
        for group in groups:
            for old in group:
                new = additions.get(old["name"])
                if (
                    new
                    and ("team_id" in old or "team_id" in new)
                    and old["bundle_key"] != new["bundle_key"]
                ):
                    raise TeamSkillConflictError("A different skill already has this name.")
    queued.skill_snapshots = snapshots
    queued.steer_turn_id = open_turn_id
    # A new request: what an earlier turn took and never recorded is this
    # turn's to take.
    queued.steer_taken = False
    await db.flush()
    await db.refresh(queued, ["steer"])
    await db.commit()


async def turn_awaits_answer(db: AsyncSession, session_id: UUID) -> bool:
    """Whether the last turn asked the user a question that is still open."""
    last_message = await db.scalar(
        select(Message).where(Message.session_id == session_id).order_by(Message.id.desc()).limit(1)
    )
    return (
        last_message is not None
        and last_message.role is MessageRole.ASSISTANT
        and awaits_answer(last_message.blocks)
    )


def awaits_answer(blocks: list[dict[str, Any]]) -> bool:
    """Whether an assistant message ends its turn on a question to the user.

    True when the message holds an ``ask_user`` call that succeeded: the
    turn stopped there to wait for the reply, and a queued message is not
    that reply. A refused call does not count — the agent retried it or
    moved on. The same reading the frontend makes to draw the question
    panel, from the same blocks, so the two cannot disagree about a turn.
    """
    asked = {
        block["tool_use_id"]
        for block in blocks
        if block.get("type") == "tool_use" and block.get("tool") == _ASK_USER_TOOL
    }
    return any(
        block.get("type") == "tool_result"
        and block.get("tool_use_id") in asked
        and not block.get("is_error")
        for block in blocks
    )
