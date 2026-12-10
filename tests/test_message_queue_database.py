"""The stop and the queue's release, against Postgres: a stop lands on the
turn it was read for and no other, and a turn starting disarms an
interrupt along with the hold. And the rename a scheduled run's session
gets once it has gone out. Opt-in (``RUN_DB_TESTS=1``) against a scratch
database at alembic head.
"""

import secrets
import uuid
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models.queued_message import QueuedMessage
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_turn import SessionTurn, SessionTurnStatus, TerminationReason
from app.models.user import User
from app.services.session import enqueue
from app.services.session.recovery import record_cancel_request, running_turn_id
from app.workers import schedule_dispatcher
from tests.conftest import requires_database

pytestmark = requires_database


@pytest.fixture
async def session_id() -> AsyncIterator[uuid.UUID]:
    """A throwaway user with one running session; everything cascades away."""
    async with AsyncSessionLocal() as db:
        name = f"queue-{secrets.token_hex(4)}"
        user = User(name=name, username=name)
        db.add(user)
        await db.flush()
        session = Session(
            user_id=user.id,
            model_id="m",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.RUNNING,
        )
        db.add(session)
        await db.commit()
    yield session.id
    async with AsyncSessionLocal() as db:
        await db.delete(await db.get(User, user.id))
        await db.commit()


async def _turn(session_id: uuid.UUID, status: SessionTurnStatus) -> int:
    async with AsyncSessionLocal() as db:
        turn = SessionTurn(session_id=session_id, query="q", status=status)
        db.add(turn)
        await db.commit()
        return turn.id


async def test_a_stop_lands_on_the_turn_it_was_read_for(session_id) -> None:
    turn_id = await _turn(session_id, SessionTurnStatus.RUNNING)
    async with AsyncSessionLocal() as db:
        assert await running_turn_id(db, session_id) == turn_id
        assert await record_cancel_request(
            db, turn_id=turn_id, reason=TerminationReason.USER_CANCELLED
        )
        await db.commit()
        turn = await db.get(SessionTurn, turn_id)
        assert turn is not None
        assert turn.cancel_reason == TerminationReason.USER_CANCELLED


async def test_a_stop_for_a_turn_that_ended_touches_nothing(session_id) -> None:
    # The turn read under the lock ended, and the session's next one
    # started, before the stop was written.
    ended = await _turn(session_id, SessionTurnStatus.COMPLETE)
    following = await _turn(session_id, SessionTurnStatus.RUNNING)
    async with AsyncSessionLocal() as db:
        assert not await record_cancel_request(
            db, turn_id=ended, reason=TerminationReason.USER_CANCELLED
        )
        await db.commit()
        turn = await db.get(SessionTurn, following)
        assert turn is not None
        assert turn.cancel_reason is None


async def test_a_turn_starting_releases_the_hold_and_disarms_the_interrupt(session_id) -> None:
    async with AsyncSessionLocal() as db:
        db.add_all(
            [
                QueuedMessage(session_id=session_id, position=0, content="a", interrupt=True),
                QueuedMessage(session_id=session_id, position=1, content="b"),
            ]
        )
        await db.flush()
        await db.execute(
            QueuedMessage.__table__.update()
            .where(QueuedMessage.session_id == session_id)
            .values(held_at=QueuedMessage.created_at)
        )
        await db.commit()

    async with AsyncSessionLocal() as db:
        await enqueue._release_held_queue(db, session_id)
        await db.commit()
        rows = (
            await db.execute(
                select(QueuedMessage.held_at, QueuedMessage.interrupt).where(
                    QueuedMessage.session_id == session_id
                )
            )
        ).all()

    assert rows == [(None, False), (None, False)]


async def _rename(monkeypatch, session_id: uuid.UUID, user_id: int) -> AsyncMock:
    async def summary(_prompt: str) -> str:
        return "Daily news"

    publish = AsyncMock()
    monkeypatch.setattr(schedule_dispatcher, "generate_title", summary)
    monkeypatch.setattr(schedule_dispatcher, "publish_session_update", publish)
    await schedule_dispatcher._rename(
        "redis", session_id=session_id, user_id=user_id, prompt="Summarise the news\nbriefly"
    )
    return publish


async def test_a_scheduled_runs_session_gets_its_summary(monkeypatch, session_id) -> None:
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        session.title = "Summarise the news"
        await db.commit()
        await db.refresh(session)
        updated_at, user_id = session.updated_at, session.user_id

    publish = await _rename(monkeypatch, session_id, user_id)

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        assert session.title == "Daily news"
        # Not activity: the session keeps its place in the list.
        assert session.updated_at == updated_at
    assert publish.await_args.kwargs["session"].title == "Daily news"


async def test_a_session_the_owner_renamed_keeps_its_name(monkeypatch, session_id) -> None:
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        session.title = "Mine"
        await db.commit()
        user_id = session.user_id

    publish = await _rename(monkeypatch, session_id, user_id)

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        assert session.title == "Mine"
    publish.assert_not_awaited()
