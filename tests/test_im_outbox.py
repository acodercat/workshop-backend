"""Sending finished turns back to their chats: which are due, how a turn's
answer is found, what moves the cursor, and when a turn is given up on.

No DB. The queries are checked as SQL; sending runs against a fake channel
and a database that only records.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.integrations.im.protocol import ChannelUnavailable, Recipient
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
    """Records statements and commits; every read answers empty."""

    instances: list["_Db"] = []
    open = 0

    def __init__(self) -> None:
        self.statements: list = []
        self.commits = 0
        _Db.instances.append(self)

    async def __aenter__(self) -> "_Db":
        _Db.open += 1
        return self

    async def __aexit__(self, *_exc) -> None:
        _Db.open -= 1

    async def execute(self, statement):
        self.statements.append(statement)
        return SimpleNamespace(all=list, scalars=lambda: SimpleNamespace(all=list))

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def db(monkeypatch) -> type[_Db]:
    _Db.instances = []
    _Db.open = 0
    monkeypatch.setattr(outbox, "AsyncSessionLocal", _Db)
    return _Db


def _cursor_moves(db: type[_Db]) -> list[str]:
    return [
        compiled_sql(statement)
        for instance in db.instances
        for statement in instance.statements
        if compiled_sql(statement).startswith("UPDATE im_conversation")
    ]


async def test_due_turns_are_the_ended_ones_beyond_each_chats_cursor() -> None:
    database = _Db()

    await outbox._due_turns(database, [5, 6])

    sql = compiled_sql(database.statements[0])
    assert "session_turn.session_id = im_conversation.session_id" in sql
    assert "im_conversation.account_id IN (5, 6)" in sql
    assert "session_turn.id > im_conversation.delivered_turn_id" in sql
    # A turn still open has no answer yet.
    assert "session_turn.status NOT IN ('PENDING', 'RUNNING')" in sql
    assert "ORDER BY im_conversation.id, session_turn.id" in sql


async def test_a_turns_answer_is_the_message_written_as_it_ended() -> None:
    # The worker writes both in one transaction, where now() is one instant:
    # an exact match, which a window between the turn's start and end is not
    # (a turn that began before the previous one's commit would take its
    # answer too).
    database = _Db()

    await outbox._answer_blocks(database, _turn(9))

    sql = compiled_sql(database.statements[0])
    assert "message.role = 'ASSISTANT'" in sql
    assert "message.created_at = '2026-12-03 09:02:00+00:00'" in sql


class TestDeliver:
    @pytest.fixture(autouse=True)
    def _answer(self, monkeypatch) -> None:
        blocks = [{"type": "text", "content": "写好了。"}]
        monkeypatch.setattr(outbox, "_answer_blocks", AsyncMock(return_value=blocks))

    async def test_sends_the_answer_and_moves_the_cursor(self, db) -> None:
        channel = FakeChannel()

        assert await outbox.Outbox()._deliver(channel, _conversation(), _turn(9))

        ((to, message),) = channel.sent
        assert to == Recipient("chat-1", "ctx-1")
        assert message.markdown == "写好了。"
        # The same for every attempt at this turn, for a platform that dedupes.
        assert message.idempotency_key == "turn-9"
        (moved,) = _cursor_moves(db)
        assert "SET delivered_turn_id=9" in moved
        # Never backwards, whatever order two passes land in.
        assert "im_conversation.delivered_turn_id < 9" in moved

    async def test_a_turn_not_sent_keeps_the_cursor(self, db) -> None:
        channel = FakeChannel(ChannelUnavailable("down"))

        assert not await outbox.Outbox()._deliver(channel, _conversation(), _turn(9))
        assert _cursor_moves(db) == []

    async def test_a_turn_that_never_goes_is_given_up_on_in_time(self, db, monkeypatch) -> None:
        # One turn the platform will never take must not silence the chat —
        # but however many passes run meanwhile, a short bad spell is ridden
        # out: passes run whenever any turn anywhere ends.
        now = [1000.0]
        monkeypatch.setattr(outbox.time, "monotonic", lambda: now[0])
        sender = outbox.Outbox()
        channel = FakeChannel(ChannelUnavailable("refused"))

        tries = []
        for _ in range(50):
            tries.append(await sender._deliver(channel, _conversation(), _turn(9)))
        now[0] += outbox._GIVE_UP_AFTER_SECONDS
        tries.append(await sender._deliver(channel, _conversation(), _turn(9)))

        assert tries == [False] * 50 + [True]
        assert len(_cursor_moves(db)) == 1

    async def test_a_retry_sends_the_message_composed_the_first_time(self, db, monkeypatch) -> None:
        # File links are signed afresh on each composition and can change
        # length, moving where a long answer is cut — while the pieces the
        # channel skips on a retry are counted.
        compositions = iter(["first ?sig=a", "second ?sig=bb"])

        async def compose(turn):
            return outbox.OutboundMessage(f"turn-{turn.id}", next(compositions))

        monkeypatch.setattr(outbox, "_compose", compose)
        sender = outbox.Outbox()
        channel = FakeChannel(ChannelUnavailable("down"))

        assert not await sender._deliver(channel, _conversation(), _turn(9))
        channel.failing_with = None
        assert await sender._deliver(channel, _conversation(), _turn(9))

        ((_to, message),) = channel.sent
        assert message.markdown == "first ?sig=a"

    async def test_no_database_session_is_open_while_the_platform_is_called(self, db) -> None:
        # A send of several pieces can take a minute; a connection held
        # that long is one the rest of the backend waits for.
        open_during_send = []

        class _Watching(FakeChannel):
            async def send(self, to, message) -> None:
                open_during_send.append(db.open)
                await super().send(to, message)

        assert await outbox.Outbox()._deliver(_Watching(), _conversation(), _turn(9))
        assert open_during_send == [0]

    async def test_a_turn_that_owes_nothing_only_moves_the_cursor(self, db, monkeypatch) -> None:
        monkeypatch.setattr(outbox, "_answer_blocks", AsyncMock(return_value=[]))
        turn = _turn(9, SessionTurnStatus.CANCELLED)
        turn.termination_reason = TerminationReason.USER_CANCELLED
        channel = FakeChannel()

        assert await outbox.Outbox()._deliver(channel, _conversation(), turn)
        assert channel.sent == []
        assert len(_cursor_moves(db)) == 1


class TestDeliverDue:
    async def _pass(self, monkeypatch, due, channels, delivered) -> list[int]:
        attempted: list[int] = []

        async def deliver(_self, _channel, _conversation, turn) -> bool:
            attempted.append(turn.id)
            return delivered(turn)

        monkeypatch.setattr(outbox, "AsyncSessionLocal", _Db)
        monkeypatch.setattr(outbox, "_due_turns", AsyncMock(return_value=due))
        monkeypatch.setattr(outbox.Outbox, "_deliver", deliver)
        self.sent = await outbox.Outbox().deliver_due(channels)
        return attempted

    async def test_no_held_channels_reads_nothing(self, monkeypatch) -> None:
        due = AsyncMock()
        monkeypatch.setattr(outbox, "_due_turns", due)

        assert await outbox.Outbox().deliver_due({}) == 0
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

    async def test_a_pass_without_the_channel_restarts_the_turns_clock(
        self, db, monkeypatch
    ) -> None:
        # Failing, then the connection down for a long while: back up, the
        # first failed send is a new bad spell, not the end of the old one.
        monkeypatch.setattr(
            outbox, "_answer_blocks", AsyncMock(return_value=[{"type": "text", "content": "好"}])
        )
        now = [1000.0]
        monkeypatch.setattr(outbox.time, "monotonic", lambda: now[0])
        due = [(_conversation(1), _turn(10))]
        monkeypatch.setattr(outbox, "_due_turns", AsyncMock(return_value=due))
        sender = outbox.Outbox()
        failing = FakeChannel(ChannelUnavailable("down"))

        await sender.deliver_due({5: failing})
        await sender.deliver_due({6: FakeChannel()})  # account 5's channel closed
        now[0] += outbox._GIVE_UP_AFTER_SECONDS
        sent = await sender.deliver_due({5: failing})

        assert sent == 0
        assert _cursor_moves(db) == []

    async def test_a_turn_no_longer_due_loses_its_clock(self, db, monkeypatch) -> None:
        monkeypatch.setattr(
            outbox, "_answer_blocks", AsyncMock(return_value=[{"type": "text", "content": "好"}])
        )
        due = AsyncMock(return_value=[(_conversation(1), _turn(10))])
        monkeypatch.setattr(outbox, "_due_turns", due)
        sender = outbox.Outbox()
        await sender.deliver_due({5: FakeChannel(ChannelUnavailable("down"))})
        assert set(sender._failing_since) == {10}

        due.return_value = []
        await sender.deliver_due({5: FakeChannel()})

        assert sender._failing_since == {}

    async def test_a_chat_whose_channel_just_closed_waits(self, monkeypatch) -> None:
        due = [(_conversation(1, account_id=6), _turn(10))]

        attempted = await self._pass(
            monkeypatch, due, {5: FakeChannel()}, delivered=lambda _t: True
        )

        assert attempted == []
