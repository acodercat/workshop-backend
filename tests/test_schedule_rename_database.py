"""The summary a scheduled run's session gets once it has gone out, against
Postgres: it replaces the first-line title and keeps the session's place,
and leaves a name the owner chose, or a deleted session, alone. Opt-in
(``RUN_DB_TESTS=1``) against a scratch database at alembic head.
"""

import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from app.database import AsyncSessionLocal
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.user import User
from app.workers import schedule_dispatcher
from tests.conftest import requires_database

pytestmark = requires_database


@pytest.fixture
async def session_id() -> AsyncIterator[uuid.UUID]:
    """A throwaway user with one finished session; everything cascades away."""
    async with AsyncSessionLocal() as db:
        name = f"rename-{secrets.token_hex(4)}"
        user = User(name=name, username=name)
        db.add(user)
        await db.flush()
        session = Session(
            user_id=user.id,
            model_id="m",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.COMPLETE,
        )
        db.add(session)
        await db.commit()
    yield session.id
    async with AsyncSessionLocal() as db:
        await db.delete(await db.get(User, user.id))
        await db.commit()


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


async def test_a_deleted_session_is_not_renamed(monkeypatch, session_id) -> None:
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        session.title = "Summarise the news"
        session.deleted_at = datetime.now(UTC)
        await db.commit()
        user_id = session.user_id

    publish = await _rename(monkeypatch, session_id, user_id)

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        assert session.title == "Summarise the news"
    publish.assert_not_awaited()
