"""What an arriving chat message does: which become a turn, which join the
queue, which are answered by the service, and which are dropped — each
once.

No DB. The queries are checked as SQL; the decisions run against stand-ins
for the session calls, so the point is the inbox's own rules.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.errors import (
    ConcurrentTaskLimitError,
    GenerationInProgressError,
    InsufficientCreditsError,
    UnconfiguredTierError,
)
from app.integrations.im.protocol import (
    ChannelUnavailable,
    InboundMessage,
    Platform,
    Recipient,
)
from app.models.session import DEFAULT_THINKING_EFFORT, Tier
from app.services.im import inbox
from app.services.im.briefing import CHAT_REMINDER
from app.services.im.notices import Notice
from tests.compiled_sql import compiled_sql
from tests.redis_fakes import FakeRedis

OWNER = "owner-1"


def _message(
    text: str = "帮我写周报", *, sender: str = OWNER, direct: bool = True
) -> InboundMessage:
    return InboundMessage(
        message_id="m-1",
        chat_id="chat-1",
        sender_id=sender,
        direct=direct,
        text=text,
        reply_context="ctx-1",
    )


def _account(owner: str | None = OWNER) -> SimpleNamespace:
    return SimpleNamespace(id=5, user_id=7, platform=Platform.WECOM, owner_external_id=owner)


class _CapturingDb:
    def __init__(self, result=None) -> None:
        self.statement = None
        self._result = result

    async def execute(self, statement):
        self.statement = statement
        return SimpleNamespace(scalar_one_or_none=lambda: self._result)


async def test_only_a_connected_account_of_an_active_user_answers() -> None:
    db = _CapturingDb()

    await inbox._answering_account(db, 5)

    sql = compiled_sql(db.statement)
    assert "im_account.id = 5" in sql
    # Reached without authentication, so a suspended owner is filtered here.
    assert "im_account.status = 'ACTIVE'" in sql
    assert "\"user\".status = 'ACTIVE'" in sql


class TestRecord:
    async def test_a_new_message_is_recorded(self) -> None:
        db = _CapturingDb(result=1)

        assert await inbox._record(db, 5, "m-1")
        # The index is the mechanism: a second arrival inserts nothing.
        assert "ON CONFLICT ON CONSTRAINT uq_im_inbound_account_message DO NOTHING" in (
            compiled_sql(db.statement)
        )

    async def test_a_redelivered_message_is_not(self) -> None:
        assert not await inbox._record(_CapturingDb(result=None), 5, "m-1")


@pytest.fixture
def session_calls(monkeypatch) -> SimpleNamespace:
    """The session layer, replaced: a session that is idle unless a test
    says otherwise."""
    calls = SimpleNamespace(
        session=SimpleNamespace(id=uuid4(), thinking_effort="xhigh"),
        send=AsyncMock(),
    )
    monkeypatch.setattr(inbox, "_session_for", AsyncMock(return_value=calls.session))
    monkeypatch.setattr(inbox, "queue_user_message", calls.send)
    return calls


class TestAct:
    async def _act(self, account, message, redis=None) -> Notice | None:
        self.db = MagicMock(execute=AsyncMock())
        return await inbox._act(self.db, redis or FakeRedis(), account, message)

    async def test_a_message_to_an_idle_session_starts_a_turn(self, session_calls) -> None:
        notice = await self._act(_account(), _message("  帮我写周报  "))

        # The chat hears the work has started; the answer follows when it ends.
        assert notice is Notice.STARTED
        sent = session_calls.send.await_args
        assert sent.args[2] is session_calls.session
        assert sent.kwargs["content"] == "帮我写周报"
        # The agent is told the reply goes to a chat.
        assert sent.kwargs["reminders"] == [CHAT_REMINDER]
        # A chat has no thinking selector: the turn thinks as its session.
        assert sent.kwargs["thinking_effort"] == "xhigh"

    async def test_someone_else_is_not_answered(self, session_calls) -> None:
        # The agent spends its owner's credits on its owner's files.
        assert await self._act(_account(), _message(sender="stranger")) is None
        session_calls.send.assert_not_awaited()

    async def test_a_message_with_no_text_is_told_so(self, session_calls) -> None:
        assert await self._act(_account(), _message("   ")) is Notice.TEXT_ONLY
        session_calls.send.assert_not_awaited()

    async def test_the_new_session_command_forgets_the_chats_session(self, session_calls) -> None:
        assert await self._act(_account(), _message(" /new ")) is Notice.NEW_SESSION

        sql = compiled_sql(self.db.execute.await_args.args[0])
        assert sql.startswith("DELETE FROM im_conversation")
        assert "im_conversation.account_id = 5" in sql
        assert "im_conversation.external_chat_id = 'chat-1'" in sql
        session_calls.send.assert_not_awaited()

    async def test_the_claim_code_makes_its_sender_the_owner(self, session_calls) -> None:
        redis = FakeRedis()
        redis.values["im:claim:5"] = "123456"
        account = _account(owner=None)

        assert await self._act(account, _message("123456", sender="first"), redis) is Notice.CLAIMED
        assert account.owner_external_id == "first"
        # The code itself is not a task.
        session_calls.send.assert_not_awaited()

    async def test_an_unclaimed_account_answers_only_to_its_code(self, session_calls) -> None:
        account = _account(owner=None)

        assert await self._act(account, _message("帮我写周报")) is Notice.UNCLAIMED
        assert account.owner_external_id is None
        session_calls.send.assert_not_awaited()


class _CommittingDb:
    def __init__(self) -> None:
        self.statement = None
        self.commits = 0

    async def __aenter__(self) -> "_CommittingDb":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def execute(self, statement) -> None:
        self.statement = statement

    async def commit(self) -> None:
        self.commits += 1


class _Db:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> "_Db":
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture
def taking(monkeypatch) -> SimpleNamespace:
    """``take_message`` with its account found and its message new."""
    parts = SimpleNamespace(
        db=_Db(),
        account=AsyncMock(return_value=_account()),
        record=AsyncMock(return_value=True),
        act=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(inbox, "AsyncSessionLocal", lambda: parts.db)
    monkeypatch.setattr(inbox, "_answering_account", parts.account)
    monkeypatch.setattr(inbox, "_record", parts.record)
    monkeypatch.setattr(inbox, "_act", parts.act)
    return parts


class TestTakeMessage:
    async def test_acts_and_commits(self, taking) -> None:
        taking.act.return_value = Notice.STARTED

        assert await inbox.take_message(FakeRedis(), 5, _message()) is Notice.STARTED
        assert taking.db.commits == 1

    async def test_a_redelivered_message_does_nothing(self, taking) -> None:
        taking.record.return_value = False

        assert await inbox.take_message(FakeRedis(), 5, _message()) is None
        taking.act.assert_not_awaited()
        assert taking.db.commits == 0

    async def test_a_group_message_is_dropped_unrecorded(self, taking) -> None:
        assert await inbox.take_message(FakeRedis(), 5, _message(direct=False)) is None
        taking.record.assert_not_awaited()

    async def test_an_account_that_should_not_answer_drops_the_message(self, taking) -> None:
        taking.account.return_value = None

        assert await inbox.take_message(FakeRedis(), 5, _message()) is None
        taking.record.assert_not_awaited()

    @pytest.mark.parametrize(
        ("refusal", "notice"),
        [
            (InsufficientCreditsError("no credits"), Notice.INSUFFICIENT_CREDITS),
            (ConcurrentTaskLimitError(3), Notice.TOO_MANY_TASKS),
            # A chat has no queue to show: a message while a turn runs is
            # turned away, to be sent again when it ends.
            (GenerationInProgressError("running"), Notice.BUSY),
            (UnconfiguredTierError("no model"), Notice.REFUSED),
        ],
    )
    async def test_a_refusal_is_said_once(self, taking, refusal, notice) -> None:
        taking.act.side_effect = refusal

        assert await inbox.take_message(FakeRedis(), 5, _message()) is notice
        # What was staged for the turn is undone; the record alone is kept,
        # so a redelivery of the message is not refused a second time.
        assert taking.db.rollbacks == 1
        assert taking.record.await_count == 2
        assert taking.db.commits == 1

    async def test_a_fault_is_not_a_refusal(self, taking) -> None:
        # Nothing recorded: the platform may deliver it again.
        taking.act.side_effect = RuntimeError("database gone")

        with pytest.raises(RuntimeError):
            await inbox.take_message(FakeRedis(), 5, _message())
        assert taking.db.commits == 0


class TestInbox:
    async def test_a_message_the_inbox_fails_on_is_tried_again(self, monkeypatch) -> None:
        take = AsyncMock(side_effect=[RuntimeError("database gone"), Notice.STARTED])
        monkeypatch.setattr(inbox, "take_message", take)
        monkeypatch.setattr(inbox.asyncio, "sleep", AsyncMock())
        say = AsyncMock()

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message())

        assert take.await_count == 2
        say.assert_awaited_once()

    async def test_a_message_that_keeps_failing_is_given_up_on_not_raised(
        self, monkeypatch
    ) -> None:
        # Raising would end the channel, and a polled feed would hand the
        # same message back for ever: the account's later messages wedged.
        # The feed moves past it, so the chat is asked to send it again.
        take = AsyncMock(side_effect=RuntimeError("bad message"))
        monkeypatch.setattr(inbox, "take_message", take)
        monkeypatch.setattr(inbox.asyncio, "sleep", AsyncMock())
        say = AsyncMock()

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message())

        assert take.await_count == inbox._ATTEMPTS
        say.assert_awaited_once_with(Recipient("chat-1", "ctx-1"), Notice.REFUSED.value)

    async def test_a_group_message_given_up_on_is_not_answered(self, monkeypatch) -> None:
        monkeypatch.setattr(inbox, "take_message", AsyncMock(side_effect=RuntimeError("down")))
        monkeypatch.setattr(inbox.asyncio, "sleep", AsyncMock())
        say = AsyncMock()

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message(direct=False))

        say.assert_not_awaited()

    async def test_the_cursor_is_kept_only_under_the_channels_credential(self, monkeypatch) -> None:
        # A channel whose credential was replaced must not write over the
        # new one's position in the feed.
        db = _CommittingDb()
        monkeypatch.setattr(inbox, "AsyncSessionLocal", lambda: db)

        await inbox.Inbox(5, "sealed", FakeRedis(), AsyncMock()).checkpoint("c-9")

        sql = compiled_sql(db.statement)
        assert "im_account.encrypted_credential = 'sealed'" in sql
        assert "receive_cursor='c-9'" in sql
        assert db.commits == 1

    async def test_says_the_notice_in_the_chat_it_came_from(self, monkeypatch) -> None:
        monkeypatch.setattr(inbox, "take_message", AsyncMock(return_value=Notice.STARTED))
        say = AsyncMock()

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message())

        say.assert_awaited_once_with(Recipient("chat-1", "ctx-1"), Notice.STARTED.value)

    async def test_says_nothing_when_there_is_nothing_to_say(self, monkeypatch) -> None:
        monkeypatch.setattr(inbox, "take_message", AsyncMock(return_value=None))
        say = AsyncMock()

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message())

        say.assert_not_awaited()

    async def test_a_notice_that_cannot_be_sent_does_not_fail_the_message(
        self, monkeypatch
    ) -> None:
        # The message is taken either way; the adapter must still acknowledge it.
        monkeypatch.setattr(inbox, "take_message", AsyncMock(return_value=Notice.STARTED))
        say = AsyncMock(side_effect=ChannelUnavailable("down"))

        await inbox.Inbox(5, "sealed", FakeRedis(), say).receive(_message())


class _SessionDb:
    """Answers the conversation read, then the session read, and records
    what was added."""

    def __init__(self, conversation, session) -> None:
        self._answers = [conversation, session]
        self.added: list = []

    async def execute(self, _statement):
        answer = self._answers.pop(0)
        return SimpleNamespace(scalar_one_or_none=lambda: answer)

    def add(self, row) -> None:
        self.added.append(row)


class TestSessionFor:
    @pytest.fixture(autouse=True)
    def _opening(self, monkeypatch) -> None:
        self.opened = SimpleNamespace(id=uuid4())
        self.build = AsyncMock(return_value=self.opened)
        monkeypatch.setattr(inbox, "build_session", self.build)

    async def test_a_chats_first_message_opens_a_session_named_by_it(self) -> None:
        db = _SessionDb(conversation=None, session=None)

        session = await inbox._session_for(
            db, _account(), _message("帮我写周报\n要点如下"), "帮我写周报\n要点如下"
        )

        assert session is self.opened
        assert self.build.await_args.kwargs["user_id"] == 7
        assert self.build.await_args.kwargs["title"] == "帮我写周报"
        # At the tier the page creates sessions at, thinking at the default.
        assert self.build.await_args.kwargs["tier"] is Tier.FAST
        assert self.build.await_args.kwargs["thinking_effort"] == DEFAULT_THINKING_EFFORT
        # It says where it came from, for the sidebar's channels.
        assert self.opened.im_platform is Platform.WECOM
        (conversation,) = db.added
        assert conversation.session_id == self.opened.id
        assert conversation.external_chat_id == "chat-1"
        # No turns yet: every one the session runs is the chat's to hear about.
        assert conversation.delivered_turn_id == 0
        assert conversation.reply_context == "ctx-1"

    async def test_a_later_message_continues_the_session(self) -> None:
        live = SimpleNamespace(id=uuid4())
        conversation = SimpleNamespace(
            session_id=live.id, delivered_turn_id=41, reply_context="old"
        )

        session = await inbox._session_for(
            _SessionDb(conversation, live), _account(), _message(), "帮我写周报"
        )

        assert session is live
        self.build.assert_not_awaited()
        assert conversation.delivered_turn_id == 41
        # The platform wants the latest message's token back with a reply.
        assert conversation.reply_context == "ctx-1"

    async def test_a_session_deleted_on_the_page_is_replaced(self) -> None:
        conversation = SimpleNamespace(
            session_id=uuid4(), delivered_turn_id=41, reply_context="old"
        )

        session = await inbox._session_for(
            _SessionDb(conversation, None), _account(), _message(), "帮我写周报"
        )

        assert session is self.opened
        assert self.opened.im_platform is Platform.WECOM
        assert conversation.session_id == self.opened.id
        assert conversation.delivered_turn_id == 0
