"""Verify schedule dispatch and history against a migrated scratch Postgres."""

from datetime import UTC, datetime, time, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from app.api.public import schedule as endpoint
from app.database import AsyncSessionLocal
from app.integrations.mail.protocol import MailProvider
from app.models.mail_account import MailAccount
from app.models.mcp_server import MCPServer
from app.models.message import Message, MessageRole
from app.models.queued_message import QueuedMessage
from app.models.schedule import Schedule, ScheduleFrequency, ScheduleSessionMode, ScheduleStatus
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_turn import SessionTurn, SessionTurnStatus, TerminationReason
from app.services.schedule import (
    connectors as schedule_connectors,
    mail_accounts as schedule_mail_accounts,
)
from app.services.session import (
    connectors as session_connectors,
    mail_accounts as session_mail_accounts,
)
from app.services.session.enqueue import credits
from app.workers import schedule_dispatcher
from tests.conftest import requires_database

pytestmark = requires_database


@pytest.fixture
async def due_schedule(monkeypatch, test_user):
    user_id = test_user["id"]
    monkeypatch.setattr(credits, "settle_open_for_user", AsyncMock())
    monkeypatch.setattr(credits, "reserve_for_turn", AsyncMock())
    monkeypatch.setattr(schedule_dispatcher, "_rename_later", Mock())

    async with AsyncSessionLocal() as db:
        schedule = Schedule(
            user_id=user_id,
            prompt="Summarise the news",
            frequency=ScheduleFrequency.DAILY,
            at_time=time(9),
            timezone="UTC",
            status=ScheduleStatus.ACTIVE,
            session_mode=ScheduleSessionMode.REUSE,
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            next_run_at=datetime.now(UTC) - timedelta(minutes=2),
        )
        db.add(schedule)
        await db.commit()
        return schedule


async def test_two_runs_share_a_session_but_have_independent_outcomes(due_schedule):
    schedule_id = due_schedule.id
    user_id = due_schedule.user_id
    enqueue_redis = AsyncMock()
    assert await schedule_dispatcher._process_one(schedule_id, enqueue_redis)
    async with AsyncSessionLocal() as db:
        schedule = await db.get(Schedule, schedule_id)
        session_id = schedule.reuse_session_id
        assert session_id is not None
        turn = await db.scalar(select(SessionTurn).where(SessionTurn.session_id == session_id))
        first_turn_id = turn.id
        turn.status = SessionTurnStatus.FAILED
        turn.termination_reason = TerminationReason.TIMEOUT
        turn.terminated_at = turn.created_at + timedelta(seconds=12)
        session = await db.get(Session, session_id)
        assert session.share_snapshot_required
        session.status = SessionStatus.FAILED
        schedule.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()

    assert await schedule_dispatcher._process_one(schedule_id, enqueue_redis)
    async with AsyncSessionLocal() as db:
        runs = (
            await db.execute(
                endpoint._runs(endpoint.ScheduleRun.schedule_id == schedule_id).order_by(
                    endpoint.ScheduleRun.id
                )
            )
        ).all()
        first, second = runs
        assert first.ScheduleRun.turn_id == first_turn_id
        assert second.ScheduleRun.turn_id != first_turn_id
        failure, pending = map(endpoint._run_response, runs)
        assert failure.session_id == pending.session_id == str(session_id)
        assert failure.turn_status is SessionTurnStatus.FAILED
        assert failure.termination_reason is TerminationReason.TIMEOUT
        assert failure.duration_seconds == 12
        assert pending.turn_status is SessionTurnStatus.PENDING
        assert pending.duration_seconds is None
        assert (await db.scalars(endpoint._unread(user_id))).all() == [failure.id]
    schedule_dispatcher._rename_later.assert_called_once()


@pytest.mark.parametrize("mode", [ScheduleSessionMode.NEW_EACH_RUN, ScheduleSessionMode.REUSE])
async def test_share_policy_survives_schedule_deletion(due_schedule, mode):
    async with AsyncSessionLocal() as db:
        due_schedule.session_mode = mode
        db.add(due_schedule)
        await db.commit()
    assert await schedule_dispatcher._process_one(due_schedule.id, AsyncMock())
    async with AsyncSessionLocal() as db:
        session_id = await db.scalar(
            select(endpoint.ScheduleRun.session_id).where(
                endpoint.ScheduleRun.schedule_id == due_schedule.id
            )
        )
        await db.delete(await db.get(Schedule, due_schedule.id))
        await db.commit()
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session.share_snapshot_required is (mode is ScheduleSessionMode.REUSE)


@pytest.fixture
async def target(due_schedule):
    async with AsyncSessionLocal() as db:
        session = Session(
            user_id=due_schedule.user_id,
            model_id="test",
            tier=Tier.FAST,
            agent_type=AgentType.FULL,
            status=SessionStatus.COMPLETE,
        )
        db.add(session)
        await db.flush()
        due_schedule.reuse_session_id = session.id
        db.add(due_schedule)
        await db.commit()
        return session


@pytest.mark.parametrize("blocker", ["held", "queued", "question"])
async def test_reuse_waits_for_the_user_without_changing_the_queue(due_schedule, target, blocker):
    held_at = datetime.now(UTC) if blocker == "held" else None
    async with AsyncSessionLocal() as db:
        if blocker == "question":
            db.add(
                Message(
                    session_id=target.id,
                    role=MessageRole.ASSISTANT,
                    blocks=[
                        {"type": "tool_use", "tool": "ask_user", "tool_use_id": "q"},
                        {"type": "tool_result", "tool_use_id": "q", "is_error": False},
                    ],
                )
            )
        else:
            db.add(QueuedMessage(session_id=target.id, position=0, content="Mine", held_at=held_at))
        await db.commit()

    assert not await schedule_dispatcher._process_one(due_schedule.id, AsyncMock())
    async with AsyncSessionLocal() as db:
        schedule = await db.get(Schedule, due_schedule.id)
        assert schedule.next_run_at == due_schedule.next_run_at
        assert schedule.reuse_session_id == target.id
        assert (
            await db.scalar(select(SessionTurn).where(SessionTurn.session_id == target.id)) is None
        )
        if blocker != "question":
            queued = await db.scalar(
                select(QueuedMessage).where(QueuedMessage.session_id == target.id)
            )
            assert queued.content == "Mine"
            assert queued.held_at == held_at


@pytest.mark.parametrize("task_has_access", [True, False])
async def test_reuse_isolates_task_picks_from_manual_switches(
    due_schedule, target, task_has_access
):
    user_id = target.user_id
    async with AsyncSessionLocal() as db:
        connector = MCPServer(
            user_id=user_id, name="Test", url="https://example.org", connected=True
        )
        mailbox = MailAccount(
            user_id=user_id,
            provider=MailProvider.GMAIL,
            external_account_id=f"test-{target.id}",
            external_user_id=str(user_id),
        )
        db.add_all([connector, mailbox])
        await db.flush()
        if task_has_access:
            await schedule_connectors.replace(db, due_schedule.id, [connector.id])
            await schedule_mail_accounts.replace(db, due_schedule.id, [mailbox.id])
        else:
            await session_connectors.add(db, target.id, connector.id)
            await session_mail_accounts.add(db, target.id, mailbox.id)
        await db.commit()

    assert await schedule_dispatcher._process_one(due_schedule.id, AsyncMock())
    async with AsyncSessionLocal() as db:
        turn = await db.scalar(select(SessionTurn).where(SessionTurn.session_id == target.id))
        assert [item["id"] for item in turn.mcp_servers] == (
            [connector.id] if task_has_access else []
        )
        assert [item["id"] for item in turn.mail_accounts] == (
            [mailbox.id] if task_has_access else []
        )
        assert await session_connectors.configured_ids(db, target.id) == (
            [] if task_has_access else [connector.id]
        )
        assert await session_mail_accounts.configured_ids(db, target.id) == (
            [] if task_has_access else [mailbox.id]
        )
