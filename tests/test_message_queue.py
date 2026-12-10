"""A session's message queue: the body a queued message takes, how one goes
out, when a finished turn waits on the user instead, and the endpoints'
own rules (only a running session takes one; a reorder is an ordering; an
interrupt stops the running turn and arms the message).

No DB — fakes stand in for the session, and ``queue_user_message`` is
replaced where the point is what it is handed.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.api.public import session as endpoint
from app.errors import (
    QueuedMessageLimitError,
    QueuedMessageNotFoundError,
    SessionIdleError,
)
from app.models.queued_message import QueuedMessage
from app.models.session import SessionStatus
from app.schemas.session import (
    QUEUED_MESSAGES_MAX,
    QueuedMessageCreate,
    QueuedMessageOrder,
)
from app.services.session import message_queue
from app.services.session.message_queue import (
    awaits_answer,
    dispatch_queued_message,
    queue_is_moving,
)

_FILE = {"file_key": "u/1/a.txt", "filename": "a.txt", "mime_type": None, "size_bytes": 3}


def _queued(queued_id: int, position: int = 0, **overrides) -> QueuedMessage:
    values = {
        "id": queued_id,
        "session_id": uuid4(),
        "position": position,
        "content": f"message {queued_id}",
        "files": [],
        "skills": [],
        "timezone": None,
        "thinking_effort": None,
        "held_at": None,
        "steer_turn_id": None,
        "steer_taken": False,
    }
    return QueuedMessage(**{**values, **overrides})


class TestBody:
    def test_carries_what_a_sent_message_carries(self) -> None:
        body = QueuedMessageCreate(
            content="  hi  ", files=[_FILE], skills=["pdf"], timezone="Asia/Shanghai"
        )

        assert body.content == "hi"
        assert body.files[0].file_key == "u/1/a.txt"
        assert body.skills == ["pdf"]
        assert body.timezone == "Asia/Shanghai"

    def test_an_empty_message_is_refused(self) -> None:
        with pytest.raises(ValidationError):
            QueuedMessageCreate(content="   ")

    def test_attachments_alone_are_a_message(self) -> None:
        assert QueuedMessageCreate(files=[_FILE]).content == ""


class TestDispatch:
    async def test_goes_out_as_the_message_it_was_queued_as(self, monkeypatch) -> None:
        sent = AsyncMock()
        monkeypatch.setattr(message_queue, "queue_user_message", sent)
        db = MagicMock(delete=AsyncMock())
        session = SimpleNamespace(id=uuid4())
        queued = _queued(1, content="hi", files=[_FILE], skills=["pdf"], timezone="Asia/Tokyo")

        await dispatch_queued_message(db, "redis", session, queued)

        db.delete.assert_awaited_once_with(queued)
        (args, kwargs) = sent.await_args
        assert args == (db, "redis", session)
        assert kwargs["content"] == "hi"
        assert [file.file_key for file in kwargs["files"]] == ["u/1/a.txt"]
        assert kwargs["skills"] == ["pdf"]
        assert kwargs["timezone"] == "Asia/Tokyo"

    async def test_goes_out_under_the_thinking_effort_it_was_queued_with(self, monkeypatch) -> None:
        sent = AsyncMock()
        monkeypatch.setattr(message_queue, "queue_user_message", sent)
        db = MagicMock(delete=AsyncMock())

        await dispatch_queued_message(
            db, "redis", SimpleNamespace(id=uuid4()), _queued(1, thinking_effort="max")
        )

        assert sent.await_args.kwargs["thinking_effort"] == "max"

    async def test_a_message_queued_not_thinking_goes_out_not_thinking(self, monkeypatch) -> None:
        # ``None`` is a choice (off), not "use the session's": it must reach
        # the enqueue as ``None``, never as the session's.
        sent = AsyncMock()
        monkeypatch.setattr(message_queue, "queue_user_message", sent)
        db = MagicMock(delete=AsyncMock())

        await dispatch_queued_message(db, "redis", SimpleNamespace(id=uuid4()), _queued(1))

        assert sent.await_args.kwargs["thinking_effort"] is None

    async def test_leaves_the_commit_to_the_enqueue(self, monkeypatch) -> None:
        # The row's removal and the turn commit together or not at all.
        monkeypatch.setattr(message_queue, "queue_user_message", AsyncMock())
        db = MagicMock(delete=AsyncMock(), commit=AsyncMock())

        await dispatch_queued_message(db, "redis", SimpleNamespace(id=uuid4()), _queued(1))

        db.commit.assert_not_awaited()


def _ask(tool_use_id: str = "call-1") -> dict:
    return {"type": "tool_use", "tool_use_id": tool_use_id, "tool": "ask_user", "args": {}}


def _result(tool_use_id: str = "call-1", **extra) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "output": "", **extra}


class TestAwaitsAnswer:
    def test_a_question_that_stood_is_waited_on(self) -> None:
        assert awaits_answer([{"type": "text", "content": "one thing"}, _ask(), _result()])

    def test_a_refused_question_is_not(self) -> None:
        assert not awaits_answer([_ask(), _result(is_error=True)])

    def test_a_refused_question_asked_again_is(self) -> None:
        blocks = [_ask("a"), _result("a", is_error=True), _ask("b"), _result("b")]

        assert awaits_answer(blocks)

    def test_another_tools_result_is_not_a_question(self) -> None:
        blocks = [
            {"type": "tool_use", "tool_use_id": "call-1", "tool": "bash", "args": {}},
            _result(),
        ]

        assert not awaits_answer(blocks)

    def test_a_plain_reply_is_not(self) -> None:
        assert not awaits_answer([{"type": "text", "content": "done"}])


class TestQueueIsMoving:
    def _session(self, status: SessionStatus) -> SimpleNamespace:
        return SimpleNamespace(status=status)

    def test_a_completed_turn_moves_its_queue(self) -> None:
        assert queue_is_moving(self._session(SessionStatus.COMPLETE), [_queued(1)])

    def test_an_empty_queue_does_not_move(self) -> None:
        assert not queue_is_moving(self._session(SessionStatus.COMPLETE), [])

    @pytest.mark.parametrize("status", [SessionStatus.CANCELLED, SessionStatus.FAILED])
    def test_a_stopped_or_failed_turn_leaves_it_to_the_user(self, status) -> None:
        assert not queue_is_moving(self._session(status), [_queued(1)])

    def test_one_held_message_holds_the_queue(self) -> None:
        queue = [_queued(1), _queued(2, 1, held_at="2026-11-18T08:00:00Z")]

        assert not queue_is_moving(self._session(SessionStatus.COMPLETE), queue)


def _endpoint_db(
    monkeypatch,
    *,
    status: SessionStatus,
    queue: list[QueuedMessage],
    thinking_effort: str | None = "high",
) -> MagicMock:
    """A request whose session is the caller's, with ``queue`` waiting."""
    session = SimpleNamespace(id=uuid4(), user_id=7, status=status, thinking_effort=thinking_effort)
    monkeypatch.setattr(endpoint, "_get_or_404", AsyncMock(return_value=session))
    monkeypatch.setattr(endpoint, "list_queued_messages", AsyncMock(return_value=queue))
    return MagicMock(add=MagicMock(), flush=AsyncMock(), commit=AsyncMock(), refresh=AsyncMock())


async def _create(db: MagicMock, body: QueuedMessageCreate | None = None) -> QueuedMessage:
    # ``__wrapped__``: the handler beneath the rate limiter, which needs a
    # real request to key on.
    return await endpoint.create_queued_message.__wrapped__(
        request=None,
        session_id=uuid4(),
        body=body or QueuedMessageCreate(content="next"),
        db=db,
        current_user=SimpleNamespace(id=7),
    )


class TestCreate:
    async def test_joins_the_end_of_the_queue(self, monkeypatch) -> None:
        db = _endpoint_db(monkeypatch, status=SessionStatus.RUNNING, queue=[_queued(1, 4)])

        queued = await _create(db)

        assert queued.position == 5
        assert queued.content == "next"
        db.commit.assert_awaited_once()

    async def test_keeps_the_thinking_effort_it_was_written_under(self, monkeypatch) -> None:
        db = _endpoint_db(monkeypatch, status=SessionStatus.RUNNING, queue=[])

        queued = await _create(db, QueuedMessageCreate(content="next", thinking_effort="xhigh"))

        assert queued.thinking_effort == "xhigh"

    async def test_an_explicit_null_queues_it_not_thinking(self, monkeypatch) -> None:
        db = _endpoint_db(
            monkeypatch, status=SessionStatus.RUNNING, queue=[], thinking_effort="max"
        )

        queued = await _create(db, QueuedMessageCreate(content="next", thinking_effort=None))

        assert queued.thinking_effort is None

    async def test_naming_none_takes_the_sessions_latest_choice_now(self, monkeypatch) -> None:
        # Resolved at enqueue: a later change to the session does not reach it.
        db = _endpoint_db(
            monkeypatch, status=SessionStatus.RUNNING, queue=[], thinking_effort="low"
        )

        queued = await _create(db)

        assert queued.thinking_effort == "low"

    async def test_an_idle_session_takes_none(self, monkeypatch) -> None:
        # The turn ended first: queued now, the message would wait behind
        # nothing, so the client is told to send it instead.
        db = _endpoint_db(monkeypatch, status=SessionStatus.COMPLETE, queue=[])

        with pytest.raises(SessionIdleError):
            await _create(db)

        db.add.assert_not_called()

    async def test_joins_a_queue_about_to_go_out(self, monkeypatch) -> None:
        # The turn completed and the dispatcher has yet to send the head: a
        # message sent now goes behind it, not ahead.
        db = _endpoint_db(monkeypatch, status=SessionStatus.COMPLETE, queue=[_queued(1, 0)])

        assert (await _create(db)).position == 1

    async def test_a_held_queue_takes_none(self, monkeypatch) -> None:
        held = _queued(1, 0, held_at="2026-11-18T08:00:00Z")
        db = _endpoint_db(monkeypatch, status=SessionStatus.COMPLETE, queue=[held])

        with pytest.raises(SessionIdleError):
            await _create(db)

    async def test_a_full_queue_takes_no_more(self, monkeypatch) -> None:
        queue = [_queued(index, index) for index in range(QUEUED_MESSAGES_MAX)]
        db = _endpoint_db(monkeypatch, status=SessionStatus.RUNNING, queue=queue)

        with pytest.raises(QueuedMessageLimitError) as excinfo:
            await _create(db)

        assert excinfo.value.details == {"limit": QUEUED_MESSAGES_MAX}


class TestReorder:
    async def _reorder(self, monkeypatch, queue: list[QueuedMessage], ids: list[int]) -> list[int]:
        db = _endpoint_db(monkeypatch, status=SessionStatus.RUNNING, queue=queue)
        reordered = await endpoint.reorder_queued_messages(
            session_id=uuid4(),
            body=QueuedMessageOrder(ids=ids),
            db=db,
            current_user=SimpleNamespace(id=7),
        )
        assert [queued.position for queued in reordered] == list(range(len(reordered)))
        return [queued.id for queued in reordered]

    async def test_takes_the_order_given(self, monkeypatch) -> None:
        queue = [_queued(1, 0), _queued(2, 1), _queued(3, 2)]

        assert await self._reorder(monkeypatch, queue, [3, 1, 2]) == [3, 1, 2]

    async def test_a_message_that_went_out_meanwhile_is_ignored(self, monkeypatch) -> None:
        queue = [_queued(2, 1), _queued(3, 2)]

        assert await self._reorder(monkeypatch, queue, [3, 1, 2]) == [3, 2]

    async def test_a_message_the_client_never_saw_keeps_its_place_after(self, monkeypatch) -> None:
        queue = [_queued(1, 0), _queued(2, 1), _queued(3, 2), _queued(4, 3)]

        assert await self._reorder(monkeypatch, queue, [2, 1]) == [2, 1, 3, 4]


class TestDelete:
    async def _delete(self, monkeypatch, *, deleted_id: int | None) -> MagicMock:
        db = _endpoint_db(monkeypatch, status=SessionStatus.RUNNING, queue=[])
        db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: deleted_id))
        await endpoint.delete_queued_message(
            session_id=uuid4(),
            queued_message_id=1,
            db=db,
            current_user=SimpleNamespace(id=7),
        )
        return db

    async def test_deletes_only_a_message_still_waiting(self, monkeypatch) -> None:
        # The delete states the condition itself: the worker's take holds no
        # session lock, so a check made before the delete could go stale.
        db = await self._delete(monkeypatch, deleted_id=1)

        statement = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert statement.startswith("DELETE FROM queued_message")
        assert "queued_message.steer_taken" in statement
        assert "session_turn.id = queued_message.steer_turn_id" in statement
        db.commit.assert_awaited_once()

    async def test_one_the_running_turn_took_is_not_found(self, monkeypatch) -> None:
        with pytest.raises(QueuedMessageNotFoundError):
            await self._delete(monkeypatch, deleted_id=None)


class TestHoldQueue:
    async def test_holds_every_message_of_the_session(self) -> None:
        # Every message, not the head: the head may be one the turn was
        # steered with, deleted when the turn records it.
        db = AsyncMock()
        session_id = uuid4()

        await message_queue.hold_queue(db, session_id)

        statement = db.execute.await_args.args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert "UPDATE queued_message SET held_at=now()" in sql
        assert "WHERE queued_message.session_id = " in sql
        assert statement.compile().params["session_id_1"] == session_id
        db.commit.assert_not_awaited()


class TestReleaseHeldQueue:
    async def test_a_turn_starting_also_disarms_an_interrupt(self) -> None:
        # Left armed, the interrupt would send its message ahead of the queue
        # once this turn — which it never stopped — ends.
        from app.services.session import enqueue

        db = AsyncMock()

        await enqueue._release_held_queue(db, uuid4())

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "SET held_at=NULL, interrupt=false" in sql
        assert "queued_message.held_at IS NOT NULL OR queued_message.interrupt" in sql


class _ScriptedDb:
    """Records statements. The second one is the mark, and ``found`` is what
    its ``RETURNING`` yields — ``None`` when the message was no longer waiting."""

    def __init__(self, found: int | None) -> None:
        self.statements: list = []
        self.found = found
        self.expired = False

    async def execute(self, statement):
        self.statements.append(statement)
        found = self.found if len(self.statements) > 1 else None
        return SimpleNamespace(scalar_one_or_none=lambda: found)

    def expire(self, _queued) -> None:
        self.expired = True


class TestMarkInterrupt:
    async def test_marks_that_message_and_clears_every_other(self) -> None:
        queued = _queued(4)
        db = _ScriptedDb(found=4)

        assert await message_queue.mark_interrupt(db, queued.session_id, queued)

        cleared, marked = (compiled_sql(statement) for statement in db.statements)
        assert "interrupt=false" in cleared
        assert f"queued_message.id != {queued.id}" in cleared
        # Still waiting, and no longer steered into the turn being stopped.
        assert "interrupt=true" in marked
        assert "steer_turn_id=NULL" in marked or "steer_turn_id=null" in marked
        assert "steer_taken=false" in marked
        assert "queued_message.steer_taken" in marked
        assert db.expired

    async def test_one_the_turn_already_took_is_not_marked(self) -> None:
        queued = _queued(4, steer_taken=True)
        db = _ScriptedDb(found=None)

        assert not await message_queue.mark_interrupt(db, queued.session_id, queued)

        assert not db.expired


def compiled_sql(statement) -> str:
    from tests.compiled_sql import compiled_sql as compile_statement

    return compile_statement(statement)


class TestInterrupt:
    async def _interrupt(self, monkeypatch, *, status: SessionStatus, queued: QueuedMessage):
        db = _endpoint_db(monkeypatch, status=status, queue=[])
        monkeypatch.setattr(endpoint, "_queued_message_or_404", AsyncMock(return_value=queued))
        self.session = endpoint._get_or_404.return_value
        self.order: list[str] = []
        self.marked = True
        self.was_unclaimed = False
        self.recorded = True

        async def mark(_db, _session_id, _queued) -> bool:
            self.order.append("mark")
            return self.marked

        async def hold(_db, _session_id) -> None:
            self.order.append("hold")

        async def unclaimed(_db, *, session_id) -> bool:
            self.order.append("unclaimed")
            return self.was_unclaimed

        async def running(_db, _session_id) -> int:
            self.order.append("running")
            return 31

        async def record(_db, *, turn_id, reason) -> bool:
            self.order.append("record")
            self.stopped_turn, self.reason = turn_id, reason
            return self.recorded

        async def refresh(obj, _attribute_names=None) -> None:
            # What the database would read back: the mark.
            obj.interrupt = True

        async def commit() -> None:
            self.order.append("commit")

        self.publish_status = AsyncMock()
        self.redis = AsyncMock()
        monkeypatch.setattr(endpoint, "mark_interrupt", mark)
        monkeypatch.setattr(endpoint, "hold_queue", hold)
        monkeypatch.setattr(endpoint, "cancel_unclaimed_turn", unclaimed)
        monkeypatch.setattr(endpoint, "running_turn_id", running)
        monkeypatch.setattr(endpoint, "record_cancel_request", record)
        monkeypatch.setattr(endpoint, "publish_session_status", self.publish_status)
        db.refresh = refresh
        db.commit = commit
        return db

    async def _call(self, db, queued: QueuedMessage):
        return await endpoint.interrupt_with_queued_message.__wrapped__(
            request=None,
            session_id=self.session.id,
            queued_message_id=queued.id,
            db=db,
            redis=self.redis,
            current_user=SimpleNamespace(id=7),
        )

    async def test_a_running_turn_is_stopped_and_the_message_marked(self, monkeypatch) -> None:
        from app.models.session_turn import TerminationReason

        queued = _queued(1, steer_turn_id=9)
        db = await self._interrupt(monkeypatch, status=SessionStatus.RUNNING, queued=queued)

        result = await self._call(db, queued)

        # The running turn's id is read under the session lock, and the stop
        # written to that turn only after the commit that drops the lock: the
        # worker's terminal write locks the turn and then the session.
        assert self.order == [
            "mark",
            "hold",
            "unclaimed",
            "running",
            "commit",
            "record",
            "commit",
        ]
        assert self.stopped_turn == 31
        assert self.reason is TerminationReason.USER_CANCELLED
        self.redis.publish.assert_awaited_once()
        assert result.stopped is False
        assert result.message.id == queued.id
        assert result.message.interrupt is True

    async def test_a_turn_that_ended_meanwhile_is_not_signalled(self, monkeypatch) -> None:
        # The session may be running its next turn by now; the cancel
        # channel is the session's, so a publish would stop that one.
        queued = _queued(1)
        db = await self._interrupt(monkeypatch, status=SessionStatus.RUNNING, queued=queued)
        self.recorded = False

        await self._call(db, queued)

        self.redis.publish.assert_not_awaited()

    async def test_an_unclaimed_turn_is_cancelled_here(self, monkeypatch) -> None:
        # No worker will send ``agent.stopped``, so the answer says the
        # turn is already stopped and the client stands its stream down.
        queued = _queued(1)
        db = await self._interrupt(monkeypatch, status=SessionStatus.RUNNING, queued=queued)
        self.was_unclaimed = True

        result = await self._call(db, queued)

        assert self.order == ["mark", "hold", "unclaimed", "commit"]
        self.redis.publish.assert_not_awaited()
        self.publish_status.assert_awaited_once()
        assert result.stopped is True
        assert result.message.id == queued.id

    async def test_with_nothing_running_there_is_nothing_to_interrupt(self, monkeypatch) -> None:
        # The message stays queued; the client stands its view down.
        queued = _queued(1)
        db = await self._interrupt(monkeypatch, status=SessionStatus.COMPLETE, queued=queued)

        with pytest.raises(SessionIdleError):
            await self._call(db, queued)

        assert self.order == []

    async def test_one_the_turn_already_took_is_not_found(self, monkeypatch) -> None:
        queued = _queued(1)
        db = await self._interrupt(monkeypatch, status=SessionStatus.RUNNING, queued=queued)
        self.marked = False

        with pytest.raises(QueuedMessageNotFoundError):
            await self._call(db, queued)

        assert self.order == ["mark"]
