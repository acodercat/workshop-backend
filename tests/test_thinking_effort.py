"""``thinking_effort``: where each request's choice lands.

The levels a body accepts are covered with the schemas
(``test_message_create_schema.py``, ``test_schedule_schema.py``); this file
covers the writes: the turn snapshot in ``queue_user_message``, which leaves
the session alone, the session's create, PATCH and send endpoints, and the
schedule's PATCH.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.public import schedule as schedule_api, session as session_api
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_turn import SessionTurn
from app.models.user import User
from app.schemas.schedule import ScheduleUpdate
from app.schemas.session import MessageCreate, SessionCreate, SessionUpdate
from app.services.session import creation, enqueue


def _session(effort: str | None) -> Session:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    return Session(
        id=uuid.uuid4(),
        user_id=7,
        model_id="m",
        title="t",
        status=SessionStatus.IDLE,
        tier=Tier.FAST,
        agent_type=AgentType.FULL,
        thinking_effort=effort,
        created_at=now,
        updated_at=now,
        pinned_at=None,
        im_platform=None,
        mail_conversation=False,
        team_task=False,
    )


async def _enqueue(monkeypatch, run_enqueue, session: Session, effort: str | None) -> SessionTurn:
    """Run ``queue_user_message`` against ``session``; return the turn it
    staged."""

    async def lock(*_args, **_kwargs) -> Session:
        return session

    monkeypatch.setattr(enqueue, "_lock_session", lock)
    db = MagicMock(flush=AsyncMock(), commit=AsyncMock())
    await run_enqueue(AsyncMock(), db, thinking_effort=effort)
    (turn,) = [
        call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], SessionTurn)
    ]
    return turn


class TestEnqueue:
    @pytest.mark.parametrize("effort", ["max", None])
    async def test_snapshots_onto_the_turn_and_leaves_the_session_alone(
        self, monkeypatch, run_enqueue, effort
    ) -> None:
        # A queued message sent long after it was written must not undo a
        # choice the owner has PATCHed since.
        session = _session("low")

        turn = await _enqueue(monkeypatch, run_enqueue, session, effort)

        assert turn.thinking_effort == effort
        assert session.thinking_effort == "low"


async def _send(monkeypatch, body: MessageCreate, session: Session) -> AsyncMock:
    queue = AsyncMock()
    monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
    monkeypatch.setattr(session_api, "queue_user_message", queue)
    await session_api.create_message.__wrapped__(
        request=MagicMock(),
        session_id=session.id,
        body=body,
        db=MagicMock(),
        redis=AsyncMock(),
        current_user=User(id=7),
    )
    return queue


class TestSendEndpoint:
    async def test_a_send_without_the_field_inherits_the_sessions(self, monkeypatch) -> None:
        queue = await _send(monkeypatch, MessageCreate(content="hi"), _session("xhigh"))

        assert queue.await_args.kwargs["thinking_effort"] == "xhigh"

    async def test_an_explicit_null_is_not_thinking(self, monkeypatch) -> None:
        body = MessageCreate(content="hi", thinking_effort=None)

        queue = await _send(monkeypatch, body, _session("xhigh"))

        assert queue.await_args.kwargs["thinking_effort"] is None

    async def test_a_level_wins_over_the_sessions(self, monkeypatch) -> None:
        body = MessageCreate(content="hi", thinking_effort="low")

        queue = await _send(monkeypatch, body, _session(None))

        assert queue.await_args.kwargs["thinking_effort"] == "low"


async def _patch(monkeypatch, session: Session, body: SessionUpdate) -> None:
    async def refresh(row: Session) -> None:
        row.updated_at = datetime(2026, 12, 2, tzinfo=UTC)

    db = MagicMock(commit=AsyncMock(), refresh=refresh)
    monkeypatch.setattr(session_api, "_get_or_404", AsyncMock(return_value=session))
    await session_api.update_session.__wrapped__(
        request=None,
        session_id=session.id,
        body=body,
        db=db,
        current_user=SimpleNamespace(id=session.user_id, name="Owner"),
    )


class TestPatchEndpoint:
    async def test_leaves_the_effort_alone_when_it_is_omitted(self, monkeypatch) -> None:
        session = _session("max")

        await _patch(monkeypatch, session, SessionUpdate(title="renamed"))

        assert session.thinking_effort == "max"

    async def test_null_turns_thinking_off(self, monkeypatch) -> None:
        session = _session("max")

        await _patch(monkeypatch, session, SessionUpdate(thinking_effort=None))

        assert session.thinking_effort is None

    async def test_a_level_replaces_the_sessions(self, monkeypatch) -> None:
        session = _session("max")

        await _patch(monkeypatch, session, SessionUpdate(thinking_effort="low"))

        assert session.thinking_effort == "low"


async def _patch_schedule(monkeypatch, schedule, body: ScheduleUpdate) -> None:
    monkeypatch.setattr(schedule_api, "_get_or_404", AsyncMock(return_value=schedule))
    monkeypatch.setattr(schedule_api.lifecycle, "apply_owner_edit", MagicMock(return_value=False))
    monkeypatch.setattr(schedule_api, "_schedule_responses", AsyncMock(return_value=[None]))
    await schedule_api.update_schedule.__wrapped__(
        request=None,
        schedule_id=1,
        body=body,
        db=MagicMock(commit=AsyncMock()),
        current_user=SimpleNamespace(id=7),
    )


class TestSchedulePatchEndpoint:
    async def test_leaves_the_effort_alone_when_it_is_omitted(self, monkeypatch) -> None:
        schedule = SimpleNamespace(id=1, thinking_effort="max")

        await _patch_schedule(monkeypatch, schedule, ScheduleUpdate(prompt="renamed"))

        assert schedule.thinking_effort == "max"

    async def test_null_turns_thinking_off(self, monkeypatch) -> None:
        schedule = SimpleNamespace(id=1, thinking_effort="max")

        await _patch_schedule(monkeypatch, schedule, ScheduleUpdate(thinking_effort=None))

        assert schedule.thinking_effort is None

    async def test_a_level_replaces_the_schedules(self, monkeypatch) -> None:
        schedule = SimpleNamespace(id=1, thinking_effort="max")

        await _patch_schedule(monkeypatch, schedule, ScheduleUpdate(thinking_effort="low"))

        assert schedule.thinking_effort == "low"


async def _create(monkeypatch, body: SessionCreate) -> AsyncMock:
    build = AsyncMock(return_value=_session(None))
    monkeypatch.setattr(session_api, "build_session", build)
    monkeypatch.setattr(
        session_api.connector_ownership, "require_owned_connectors", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(session_api.mail_accounts, "require_owned", AsyncMock(return_value=[]))
    await session_api.create_session.__wrapped__(
        request=MagicMock(),
        body=body,
        db=MagicMock(commit=AsyncMock(), refresh=AsyncMock()),
        current_user=User(id=7),
    )
    return build


class TestCreateEndpoint:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            (SessionCreate(), "high"),
            (SessionCreate(thinking_effort=None), None),
            (SessionCreate(thinking_effort="low"), "low"),
        ],
    )
    async def test_builds_the_session_with_the_bodys_effort(
        self, monkeypatch, body: SessionCreate, expected: str | None
    ) -> None:
        build = await _create(monkeypatch, body)

        assert build.await_args.kwargs["thinking_effort"] == expected

    async def test_a_body_that_names_no_tier_runs_at_fast(self, monkeypatch) -> None:
        # The composer offers no model choice and leaves the tier out.
        build = await _create(monkeypatch, SessionCreate())

        assert build.await_args.kwargs["tier"] is Tier.FAST


def test_the_fast_tier_runs_hkgai_v3() -> None:
    # The one model a new session runs on, so it must also be permitted and
    # priced: ``resolve_tier`` raises otherwise.
    assert creation.resolve_tier(Tier.FAST) == "HKGAI-V3"
