"""The message queue dispatcher: which sessions it selects, and what it does
with the head of one queue — send it, hold the queue, or leave it for the
next tick.

No DB. The candidate query is checked as SQL; ``_dispatch_next`` runs
against a fake session, with ``dispatch_queued_message`` replaced so the
point is the dispatcher's own decisions.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.errors import ConcurrentTaskLimitError, InsufficientCreditsError
from app.workers import message_queue_dispatcher as dispatcher
from tests.compiled_sql import compiled_sql


class _Rows:
    def scalars(self) -> "_Rows":
        return self

    def all(self) -> list:
        return []


class _CapturingDb:
    statement = None

    async def execute(self, statement) -> _Rows:
        self.statement = statement
        return _Rows()


async def test_selects_completed_sessions_whose_queue_nobody_holds() -> None:
    db = _CapturingDb()

    await dispatcher._list_candidates(db)

    sql = compiled_sql(db.statement)
    # Driven from the queue, so only sessions that have one are read.
    assert "session.id IN (SELECT queued_message.session_id" in sql
    # A cancelled or failed turn is not selected: its queue waits for the user.
    assert "session.status = 'COMPLETE'" in sql
    assert "session.deleted_at IS NULL" in sql
    # Reached without authentication, so a suspended owner is filtered here.
    assert "\"user\".status = 'ACTIVE'" in sql
    assert "queued_message.held_at IS NOT NULL" in sql
    # One session per owner, the cap being per owner — and every owner: a
    # fixed batch could be filled, tick after tick, by owners at their cap.
    assert "DISTINCT ON (session.user_id)" in sql
    assert "LIMIT" not in sql


class _FakeDb:
    """Answers the locked re-read with ``session`` and records the rest."""

    def __init__(self, session) -> None:
        self._session = session
        self.commits = 0
        self.rollbacks = 0
        self.statements: list = []

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(scalar_one_or_none=lambda: self._session)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FakeSession:
    def __init__(self, db) -> None:
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *_exc) -> bool:
        return False


def _patch(monkeypatch, *, queue_length: int = 2, awaits_answer: bool = False, dispatch=None):
    """Wire ``_dispatch_next`` to a completed session with a queue."""
    session = SimpleNamespace(id=uuid4())
    db = _FakeDb(session)
    queue = [SimpleNamespace(id=index + 1) for index in range(queue_length)]
    dispatch = dispatch or AsyncMock()
    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(db))
    monkeypatch.setattr(dispatcher, "list_queued_messages", AsyncMock(return_value=queue))
    monkeypatch.setattr(dispatcher, "_turn_awaits_answer", AsyncMock(return_value=awaits_answer))
    monkeypatch.setattr(dispatcher, "dispatch_queued_message", dispatch)
    return SimpleNamespace(db=db, queue=queue, session=session, dispatch=dispatch)


def _held(db: _FakeDb) -> list[str]:
    return [
        compiled_sql(statement)
        for statement in db.statements
        if "held_at" in compiled_sql(statement)
    ]


async def test_sends_the_head_of_the_queue(monkeypatch) -> None:
    wired = _patch(monkeypatch)

    assert await dispatcher._dispatch_next(wired.session.id, "redis")

    wired.dispatch.assert_awaited_once_with(wired.db, "redis", wired.session, wired.queue[0])
    assert not _held(wired.db)


async def test_an_emptied_queue_sends_nothing(monkeypatch) -> None:
    # The owner deleted the last message between the scan and the lock.
    wired = _patch(monkeypatch, queue_length=0)

    assert not await dispatcher._dispatch_next(wired.session.id, "redis")

    wired.dispatch.assert_not_awaited()


async def test_a_turn_that_asked_a_question_holds_the_queue(monkeypatch) -> None:
    wired = _patch(monkeypatch, awaits_answer=True)

    assert not await dispatcher._dispatch_next(wired.session.id, "redis")

    wired.dispatch.assert_not_awaited()
    assert "WHERE queued_message.id = 1" in _held(wired.db)[0]
    assert wired.db.commits == 1


async def test_a_refusal_holds_the_queue(monkeypatch) -> None:
    refusal = InsufficientCreditsError("not enough")
    wired = _patch(monkeypatch, dispatch=AsyncMock(side_effect=refusal))

    assert not await dispatcher._dispatch_next(wired.session.id, "redis")

    # Rolled back first — the failed attempt took the row out — then held.
    assert wired.db.rollbacks == 1
    assert "WHERE queued_message.id = 1" in _held(wired.db)[0]
    assert wired.db.commits == 1


async def test_a_failed_send_holds_the_queue(monkeypatch) -> None:
    # Not a refusal but a crash: retrying every tick would fail the same way.
    wired = _patch(monkeypatch, dispatch=AsyncMock(side_effect=RuntimeError("boom")))

    assert not await dispatcher._dispatch_next(wired.session.id, "redis")

    assert wired.db.rollbacks == 1
    assert "WHERE queued_message.id = 1" in _held(wired.db)[0]


async def test_the_running_task_cap_is_tried_again_not_held(monkeypatch) -> None:
    wired = _patch(monkeypatch, dispatch=AsyncMock(side_effect=ConcurrentTaskLimitError(3)))

    with pytest.raises(ConcurrentTaskLimitError):
        await dispatcher._dispatch_next(wired.session.id, "redis")

    assert not _held(wired.db)
    assert wired.db.commits == 0


class _LockDb:
    """Grants the tick's advisory lock."""

    async def execute(self, _statement, _params=None):
        return SimpleNamespace(scalar=lambda: True)


def _patch_tick(monkeypatch, candidates: list, congested: set) -> list:
    """Run ``_tick`` over ``candidates`` (oldest first), with the sessions in
    ``congested`` at their owner's running-task cap. Returns the sessions
    attempted, in order."""
    attempts: list = []

    async def list_candidates(_db):
        return candidates

    async def dispatch_next(session_id, _redis):
        attempts.append(session_id)
        if session_id in congested:
            raise ConcurrentTaskLimitError(3)
        return True

    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(_LockDb()))
    monkeypatch.setattr(dispatcher, "_list_interrupt_candidates", AsyncMock(return_value=[]))
    monkeypatch.setattr(dispatcher, "_list_candidates", list_candidates)
    monkeypatch.setattr(dispatcher, "_dispatch_next", dispatch_next)
    return attempts


async def test_a_congested_owner_is_passed_over_for_the_next_tick(monkeypatch) -> None:
    # Congestion, not a refusal: nothing is held, and the others go out.
    congested, free = uuid4(), uuid4()
    attempts = _patch_tick(monkeypatch, [congested, free], congested={congested})

    assert await dispatcher._tick("redis") == 1
    assert attempts == [congested, free]


async def test_selects_a_session_whose_interrupt_is_waiting_on_a_stopped_turn() -> None:
    db = _CapturingDb()

    await dispatcher._list_interrupt_candidates(db)

    sql = compiled_sql(db.statement)
    assert "queued_message.interrupt IS true" in sql
    # The turn being stopped is not COMPLETE, and the queue is held: the
    # ordinary scan selects neither.
    assert "session.status != 'RUNNING'" in sql
    assert "session.status = 'COMPLETE'" not in sql
    assert "held_at" not in sql
    assert "session.deleted_at IS NULL" in sql
    assert "\"user\".status = 'ACTIVE'" in sql
    assert "DISTINCT ON (session.user_id)" in sql


async def test_sends_the_armed_message_once_the_turn_has_stopped(monkeypatch) -> None:
    session = SimpleNamespace(id=uuid4())
    db = _FakeDb(session)
    armed = SimpleNamespace(id=7)
    dispatch = AsyncMock()
    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(db))
    monkeypatch.setattr(dispatcher, "_interrupt_message", AsyncMock(return_value=armed))
    monkeypatch.setattr(dispatcher, "dispatch_queued_message", dispatch)

    assert await dispatcher._dispatch_interrupt(session.id, "redis")

    dispatch.assert_awaited_once_with(db, "redis", session, armed)
    assert not _held(db)


async def test_a_turn_still_running_is_not_sent_yet(monkeypatch) -> None:
    # The candidate snapshot went stale: the worker has not stopped.
    db = _FakeDb(None)
    asked = AsyncMock()
    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(db))
    monkeypatch.setattr(dispatcher, "_interrupt_message", asked)
    monkeypatch.setattr(dispatcher, "dispatch_queued_message", AsyncMock())

    assert not await dispatcher._dispatch_interrupt(uuid4(), "redis")

    asked.assert_not_awaited()


async def test_a_refused_interrupt_clears_the_flag_and_holds(monkeypatch) -> None:
    session = SimpleNamespace(id=uuid4())
    db = _FakeDb(session)
    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(db))
    monkeypatch.setattr(
        dispatcher, "_interrupt_message", AsyncMock(return_value=SimpleNamespace(id=7))
    )
    monkeypatch.setattr(
        dispatcher,
        "dispatch_queued_message",
        AsyncMock(side_effect=InsufficientCreditsError("not enough")),
    )

    assert not await dispatcher._dispatch_interrupt(session.id, "redis")

    assert db.rollbacks == 1
    held = _held(db)[0]
    assert "WHERE queued_message.id = 7" in held
    assert "interrupt=false" in held


async def test_an_interrupt_at_the_running_task_cap_keeps_its_flag(monkeypatch) -> None:
    session = SimpleNamespace(id=uuid4())
    db = _FakeDb(session)
    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(db))
    monkeypatch.setattr(
        dispatcher, "_interrupt_message", AsyncMock(return_value=SimpleNamespace(id=7))
    )
    monkeypatch.setattr(
        dispatcher,
        "dispatch_queued_message",
        AsyncMock(side_effect=ConcurrentTaskLimitError(3)),
    )

    with pytest.raises(ConcurrentTaskLimitError):
        await dispatcher._dispatch_interrupt(session.id, "redis")

    assert not _held(db)
    assert db.commits == 0


async def test_an_interrupt_goes_out_before_the_ordinary_queue(monkeypatch) -> None:
    # Arming an interrupt holds the queue, so the ordinary scan should not
    # select that session as well. Should it, the armed message, not the
    # head, is the one that goes, and it goes once.
    armed, ordinary = uuid4(), uuid4()
    interrupt_attempts: list = []
    ordinary_attempts: list = []

    async def list_interrupts(_db):
        return [armed]

    async def list_candidates(_db):
        return [armed, ordinary]

    async def dispatch_interrupt(session_id, _redis):
        interrupt_attempts.append(session_id)
        return True

    async def dispatch_next(session_id, _redis):
        ordinary_attempts.append(session_id)
        return True

    monkeypatch.setattr(dispatcher, "AsyncSessionLocal", lambda: _FakeSession(_LockDb()))
    monkeypatch.setattr(dispatcher, "_list_interrupt_candidates", list_interrupts)
    monkeypatch.setattr(dispatcher, "_list_candidates", list_candidates)
    monkeypatch.setattr(dispatcher, "_dispatch_interrupt", dispatch_interrupt)
    monkeypatch.setattr(dispatcher, "_dispatch_next", dispatch_next)

    assert await dispatcher._tick("redis") == 2
    assert interrupt_attempts == [armed]
    assert ordinary_attempts == [ordinary]


async def test_a_turn_ending_starts_the_next_tick_at_once(monkeypatch) -> None:
    # The gap is far longer than the test: only the announcement ends it.
    monkeypatch.setattr(dispatcher, "_TICK_SECONDS", 3600)
    ticks = asyncio.Queue()

    async def tick(_redis) -> int:
        ticks.put_nowait(None)
        return 0

    monkeypatch.setattr(dispatcher, "_tick", tick)
    turn_ended = asyncio.Event()
    task = asyncio.create_task(dispatcher._dispatch_forever("redis", turn_ended))
    try:
        async with asyncio.timeout(1):
            await ticks.get()
            assert ticks.empty()
            turn_ended.set()
            await ticks.get()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
