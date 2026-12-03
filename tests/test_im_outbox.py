"""Sending finished turns back to their chats: which are due, what moves
the cursor, and what holds a chat's later turns back.

No DB. The due query is checked as SQL; ``_deliver`` runs against a fake
channel and a database that only records.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.integrations.im.protocol import ChannelRejected, ChannelUnavailable, Recipient
from app.models.session_turn import SessionTurnStatus, TerminationReason
from app.services.im import outbox
from tests.compiled_sql import compiled_sql
from tests.im_fakes import FakeChannel


def _conversation(conversation_id: int = 1, account_id: int = 5) -> SimpleNamespace:
    return SimpleNamespace(
        id=conversation_id,
        account_id=account_id,
        external_chat_id="chat-1",
        reply_context="ctx-1",
        session_id=uuid4(),
    )


def _turn(turn_id: int, status: SessionTurnStatus = SessionTurnStatus.COMPLETE) -> SimpleNamespace:
    started = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    return SimpleNamespace(
        id=turn_id,
        session_id=uuid4(),
        status=status,
        termination_reason=TerminationReason.COMPLETED,
        created_at=started,
        terminated_at=started + timedelta(minutes=2),
    )


class _Db:
    def __init__(self) -> None:
        self.statements: list = []
        self.commits = 0

    async def __aenter__(self) -> "_Db":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(all=list, scalars=lambda: SimpleNamespace(all=list))

    async def commit(self) -> None:
        self.commits += 1


async def test_due_turns_are_the_ended_ones_beyond_each_chats_cursor() -> None:
    db = _Db()

    await outbox._due_turns(db, [5, 6])

    sql = compiled_sql(db.statements[0])
    assert "session_turn.session_id = im_conversation.session_id" in sql
    assert "im_conversation.account_id IN (5, 6)" in sql
    assert "session_turn.id > im_conversation.delivered_turn_id" in sql
    # A turn still open has no answer yet.
    assert "session_turn.status NOT IN ('PENDING', 'RUNNING')" in sql
    assert "ORDER BY im_conversation.id, session_turn.id" in sql


async def test_a_turns_answer_is_the_assistant_message_written_as_it_ended() -> None:
    db = _Db()
    turn = _turn(9)

    await outbox._answer_blocks(db, turn)

    sql = compiled_sql(db.statements[0])
    assert "message.role = 'ASSISTANT'" in sql
    assert "message.created_at >= '2026-12-03 09:00:00+00:00'" in sql
    assert "message.created_at <= '2026-12-03 09:02:00+00:00'" in sql


class TestDeliver:
    @pytest.fixture(autouse=True)
    def _answer(self, monkeypatch) -> None:
        blocks = [{"type": "text", "content": "写好了。"}]
        monkeypatch.setattr(outbox, "_answer_blocks", AsyncMock(return_value=blocks))

    async def test_sends_the_answer_and_moves_the_cursor(self) -> None:
        db, channel = _Db(), FakeChannel()

        assert await outbox._deliver(db, channel, _conversation(), _turn(9))

        ((to, message),) = channel.sent
        assert to == Recipient("chat-1", "ctx-1")
        assert message.markdown == "写好了。"
        # The same for every attempt at this turn, for a platform that dedupes.
        assert message.idempotency_key == "turn-9"
        sql = compiled_sql(db.statements[0])
        assert "SET delivered_turn_id=9" in sql
        # Never backwards, whatever order two passes land in.
        assert "im_conversation.delivered_turn_id < 9" in sql
        assert db.commits == 1

    async def test_a_platform_that_is_down_leaves_the_cursor(self) -> None:
        db = _Db()

        assert not await outbox._deliver(
            db, FakeChannel(ChannelUnavailable("down")), _conversation(), _turn(9)
        )
        assert db.statements == []
        assert db.commits == 0

    async def test_a_message_the_platform_will_never_take_is_passed_over(self) -> None:
        # Holding the chat's later turns behind it would lose them too.
        db = _Db()

        assert await outbox._deliver(
            db, FakeChannel(ChannelRejected("window closed")), _conversation(), _turn(9)
        )
        assert db.commits == 1

    async def test_a_turn_that_owes_nothing_only_moves_the_cursor(self, monkeypatch) -> None:
        monkeypatch.setattr(outbox, "_answer_blocks", AsyncMock(return_value=[]))
        turn = _turn(9, SessionTurnStatus.CANCELLED)
        turn.termination_reason = TerminationReason.USER_CANCELLED
        db, channel = _Db(), FakeChannel()

        assert await outbox._deliver(db, channel, _conversation(), turn)
        assert channel.sent == []
        assert db.commits == 1


class TestDeliverDue:
    async def _pass(self, monkeypatch, due, channels, delivered) -> list[int]:
        attempted: list[int] = []

        async def deliver(_db, _channel, _conversation, turn) -> bool:
            attempted.append(turn.id)
            return delivered(turn)

        monkeypatch.setattr(outbox, "AsyncSessionLocal", _Db)
        monkeypatch.setattr(outbox, "_due_turns", AsyncMock(return_value=due))
        monkeypatch.setattr(outbox, "_deliver", deliver)
        self.sent = await outbox.deliver_due(channels)
        return attempted

    async def test_no_held_channels_reads_nothing(self, monkeypatch) -> None:
        due = AsyncMock()
        monkeypatch.setattr(outbox, "_due_turns", due)

        assert await outbox.deliver_due({}) == 0
        due.assert_not_awaited()

    async def test_a_turn_not_sent_holds_back_the_chats_later_ones(self, monkeypatch) -> None:
        first, second = _conversation(1), _conversation(2)
        due = [(first, _turn(10)), (first, _turn(11)), (second, _turn(12))]

        attempted = await self._pass(
            monkeypatch, due, {5: FakeChannel()}, delivered=lambda turn: turn.id != 10
        )

        # In order within a chat; another chat is not held up by it.
        assert attempted == [10, 12]
        assert self.sent == 1

    async def test_a_turn_that_fails_holds_up_only_its_chat(self, monkeypatch) -> None:
        # A link that cannot be signed must not stall every other chat.
        first, second = _conversation(1), _conversation(2)
        due = [(first, _turn(10)), (first, _turn(11)), (second, _turn(12))]

        def delivered(turn) -> bool:
            if turn.id == 10:
                raise KeyError("file_key")
            return True

        attempted = await self._pass(monkeypatch, due, {5: FakeChannel()}, delivered)

        assert attempted == [10, 12]
        assert self.sent == 1

    async def test_a_chat_whose_channel_just_closed_waits(self, monkeypatch) -> None:
        due = [(_conversation(1, account_id=6), _turn(10))]

        attempted = await self._pass(
            monkeypatch, due, {5: FakeChannel()}, delivered=lambda _turn: True
        )

        assert attempted == []
