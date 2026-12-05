"""The user's click on an email the agent drafted (``app.services.mail.drafts``):
which draft it may be, that it goes out once, and what the agent is told.

The outbox is faked — what reaches Composio is ``test_mail_outbox``'s.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.errors import (
    MailAccessLostError,
    MailAccountNotFoundError,
    MailDraftAlreadyHandledError,
    MailDraftInvalidError,
    MailDraftNotFoundError,
    MailProviderUnavailableError,
)
from app.integrations.mail.protocol import (
    Mailbox,
    MailDeliveryError,
    MailProvider,
    OutgoingMail,
)
from app.models.mail_account import MailAccount
from app.models.mail_draft import MailDraft, MailDraftAction, MailDraftStatus
from app.schemas.mail import MailDraftCreate
from app.services.mail import drafts
from tests.compiled_sql import compiled_sql

USER_ID = 7
SESSION_ID = uuid.uuid4()
CALL = "toolu_1"


def _blocks(args: dict | None = None, *, is_error: bool = False) -> list[dict]:
    args = args or {
        "provider": "gmail",
        "to": [" ann@example.com "],
        "cc": [],
        "subject": "Lunch",
        "body": "Friday?",
    }
    return [
        {"type": "text", "text": "Here is a draft."},
        {"type": "tool_use", "tool_use_id": CALL, "tool": "email_draft", "args": args},
        {"type": "tool_result", "tool_use_id": CALL, "tool": "email_draft", "is_error": is_error},
    ]


def _approved(**overrides) -> MailDraftCreate:
    fields = {
        "action": MailDraftAction.SEND,
        "to": ["ann@example.com"],
        "cc": [],
        "subject": "Lunch",
        "body": "Friday?",
    } | overrides
    return MailDraftCreate(**fields)


class FakeOutbox:
    """Records what it was asked; raises ``failure`` when set."""

    def __init__(self, failure: MailDeliveryError | None = None) -> None:
        self.failure = failure
        self.calls: list[tuple[str, Mailbox, OutgoingMail]] = []

    async def send(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        await self._record("send", mailbox, mail)

    async def save_draft(self, mailbox: Mailbox, mail: OutgoingMail) -> None:
        await self._record("save_draft", mailbox, mail)

    async def _record(self, method: str, mailbox: Mailbox, mail: OutgoingMail) -> None:
        self.calls.append((method, mailbox, mail))
        if self.failure is not None:
            raise self.failure


@pytest.fixture
def outbox(monkeypatch) -> FakeOutbox:
    fake = FakeOutbox()
    monkeypatch.setattr(drafts, "mail_outbox", lambda: fake)
    return fake


def _db(
    blocks: list[dict] | None = None,
    *,
    mailbox_on: bool = True,
    commit_error: Exception | None = None,
) -> MagicMock:
    """A session whose assistant messages hold ``blocks``, with the user's
    Gmail switched on unless ``mailbox_on`` is false. The first commit — the
    claim — raises ``commit_error`` when given."""
    account = MailAccount(
        id=3,
        user_id=USER_ID,
        provider=MailProvider.GMAIL,
        external_account_id="ca_1",
        external_user_id="hkgai-office:7",
    )
    commits = [commit_error]
    events: list[str] = []

    async def commit() -> None:
        error = commits.pop(0) if commits else None
        if error is not None:
            raise error
        events.append("commit")

    async def delete(row: object) -> None:
        events.append("delete")

    db = MagicMock(
        execute=AsyncMock(return_value=MagicMock(scalars=lambda: [blocks or _blocks()])),
        scalar=AsyncMock(return_value=account if mailbox_on else None),
        add=MagicMock(),
        commit=AsyncMock(side_effect=commit),
        rollback=AsyncMock(),
        delete=AsyncMock(side_effect=delete),
    )
    db.events = events
    return db


async def _act(db: MagicMock, approved: MailDraftCreate | None = None) -> MailDraft:
    return await drafts.act_on_draft(db, USER_ID, SESSION_ID, CALL, approved or _approved())


class TestReadingTheProposal:
    def test_reads_the_call_with_its_addresses_trimmed(self):
        # Stored as the model wrote them, before the worker trimmed them.
        proposed = drafts.proposed_draft(_blocks(), CALL)

        assert proposed is not None
        assert (proposed.provider, proposed.to, proposed.reply_to) == (
            MailProvider.GMAIL,
            ("ann@example.com",),
            None,
        )

    def test_a_refused_call_is_no_draft(self):
        assert drafts.proposed_draft(_blocks(is_error=True), CALL) is None

    def test_a_call_still_running_is_no_draft(self):
        assert drafts.proposed_draft(_blocks()[:2], CALL) is None

    def test_another_tool_is_no_draft(self):
        blocks = _blocks()
        blocks[1]["tool"] = "email_read"

        assert drafts.proposed_draft(blocks, CALL) is None

    def test_a_reply_carries_the_message_it_answers(self):
        proposed = drafts.proposed_draft(
            _blocks({"provider": "outlook", "to": [], "body": "Yes", "reply_to": "AAMk="}), CALL
        )

        assert proposed is not None
        assert (proposed.provider, proposed.to, proposed.reply_to) == (
            MailProvider.OUTLOOK,
            (),
            "AAMk=",
        )


class TestActing:
    async def test_sends_what_the_user_approved_from_the_sessions_mailbox(self, outbox):
        db = _db()

        draft = await _act(db, _approved(body="Friday at noon?"))

        method, mailbox, mail = outbox.calls[0]
        assert method == "send"
        assert (mailbox.grant_id, mailbox.owner_id) == ("ca_1", "hkgai-office:7")
        assert mail.body == "Friday at noon?"
        assert (draft.status, draft.edited) == (MailDraftStatus.DONE, True)
        assert draft.completed_at is not None
        # Claimed, then completed.
        assert db.events == ["commit", "commit"]

    async def test_an_unchanged_draft_is_not_edited(self, outbox):
        draft = await _act(_db())

        assert draft.edited is False

    async def test_an_address_in_another_case_is_not_an_edit(self, outbox):
        # Mail services ignore the case, and so does the card's own check.
        draft = await _act(_db(), _approved(to=["Ann@Example.com"]))

        assert draft.edited is False

    async def test_saving_asks_for_a_draft_not_a_send(self, outbox):
        await _act(_db(), _approved(action=MailDraftAction.SAVE))

        assert outbox.calls[0][0] == "save_draft"

    async def test_a_reply_answers_the_message_the_agent_named(self, outbox):
        blocks = _blocks({"provider": "gmail", "to": [], "body": "Yes", "reply_to": "19a0"})

        await _act(_db(blocks), _approved(to=[], subject=""))

        assert outbox.calls[0][2].reply_to == "19a0"

    async def test_no_such_draft_in_the_session(self, outbox):
        with pytest.raises(MailDraftNotFoundError):
            await _act(_db([{"type": "text", "text": "hi"}]))

        assert outbox.calls == []

    async def test_a_refused_call_cannot_be_sent(self, outbox):
        with pytest.raises(MailDraftNotFoundError):
            await _act(_db(_blocks(is_error=True)))

    async def test_a_mailbox_not_on_in_the_session_cannot_send(self, outbox):
        db = _db(mailbox_on=False)

        with pytest.raises(MailAccountNotFoundError):
            await _act(db)

        sql = compiled_sql(db.scalar.await_args.args[0])
        assert f"mail_account.user_id = {USER_ID}" in sql
        assert "session_mail_account.session_id" in sql

    async def test_a_new_message_needs_someone_to_go_to(self, outbox):
        with pytest.raises(MailDraftInvalidError):
            await _act(_db(), _approved(to=[], cc=["bo@example.com"]))

    async def test_a_second_click_sends_nothing(self, outbox):
        # The first click's claim is committed: the second runs into it.
        claimed = IntegrityError(
            "INSERT", {}, Exception('violates "uq_mail_draft_session_id_tool_use_id"')
        )
        db = _db(commit_error=claimed)

        with pytest.raises(MailDraftAlreadyHandledError):
            await _act(db)

        assert outbox.calls == []
        db.rollback.assert_awaited_once()

    async def test_a_failure_releases_the_claim_so_the_user_can_retry(self, outbox):
        outbox.failure = MailDeliveryError("down")
        db = _db()

        with pytest.raises(MailProviderUnavailableError):
            await _act(db)

        assert db.events == ["commit", "delete", "commit"]

    async def test_a_lost_grant_says_so(self, outbox):
        outbox.failure = MailDeliveryError("revoked", access_lost=True)

        with pytest.raises(MailAccessLostError):
            await _act(_db())

    async def test_nothing_goes_out_without_an_outbox(self, monkeypatch):
        monkeypatch.setattr(drafts, "mail_outbox", lambda: None)

        with pytest.raises(MailProviderUnavailableError):
            await _act(_db())


def _handled(**overrides) -> MailDraft:
    fields = {
        "session_id": SESSION_ID,
        "tool_use_id": CALL,
        "provider": MailProvider.GMAIL,
        "action": MailDraftAction.SEND,
        "status": MailDraftStatus.DONE,
        "to": ["ann@example.com"],
        "cc": [],
        "subject": "Lunch",
        "body": "Friday?",
        "edited": False,
        "reported_at": None,
    } | overrides
    return MailDraft(**fields)


def _report_db(rows: list[MailDraft]) -> MagicMock:
    """Answers the query with the rows not yet reported, as the real one."""

    async def execute(statement: object) -> SimpleNamespace:
        waiting = [row for row in rows if row.reported_at is None]
        return SimpleNamespace(scalars=lambda: waiting)

    return MagicMock(execute=AsyncMock(side_effect=execute))


class TestTellingTheAgent:
    async def test_a_handled_draft_is_told_once(self):
        rows = [_handled()]
        db = _report_db(rows)

        first = await drafts.report_handled(db, SESSION_ID)
        second = await drafts.report_handled(db, SESSION_ID)

        assert len(first) == 1 and "sent it from Gmail, as you wrote it" in first[0]
        assert second == []

    async def test_only_finished_unreported_drafts_are_read(self):
        db = _report_db([])

        await drafts.report_handled(db, SESSION_ID)

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "mail_draft.status = 'DONE'" in sql
        assert "mail_draft.reported_at IS NULL" in sql
        assert "FOR UPDATE" in sql

    async def test_an_edited_draft_is_told_as_approved(self):
        (report,) = await drafts.report_handled(
            _report_db([_handled(edited=True, body="Friday at noon?")]), SESSION_ID
        )

        assert "after editing it" in report
        assert "Friday at noon?" in report

    async def test_a_saved_draft_is_told_unsent(self):
        (report,) = await drafts.report_handled(
            _report_db([_handled(action=MailDraftAction.SAVE)]), SESSION_ID
        )

        assert "saved it to their Gmail drafts, unsent" in report


async def test_the_enqueue_tells_the_turn(run_enqueue, monkeypatch) -> None:
    from app.models.session_turn import SessionTurn
    from app.services.session import enqueue

    async def reports(*_args: object) -> list[str]:
        return ["The user sent it."]

    monkeypatch.setattr(enqueue.mail_drafts, "report_handled", reports)
    turns: list[SessionTurn] = []

    def recorded(**fields: object) -> SessionTurn:
        turns.append(SessionTurn(**fields))
        return turns[-1]

    monkeypatch.setattr(enqueue, "SessionTurn", recorded)

    await run_enqueue(AsyncMock())

    assert turns[0].reminders == ["The user sent it."]


class TestTheRequest:
    @pytest.mark.parametrize(
        "address",
        ["Ann <ann@example.com>", "ann@example", "a,b@example.com", "ann @example.com"],
    )
    def test_only_a_bare_address_is_accepted(self, address):
        # The worker's rule: what the agent proposes, the user can send.
        with pytest.raises(ValueError):
            _approved(to=[address])

    def test_addresses_are_trimmed(self):
        assert _approved(to=[" ann@example.com "]).to == ["ann@example.com"]

    def test_too_many_recipients_in_all(self):
        many = [f"p{i}@example.com" for i in range(11)]

        with pytest.raises(ValueError):
            _approved(to=many, cc=many)

    def test_a_blank_text_is_refused(self):
        with pytest.raises(ValueError):
            _approved(body="  \n ")


class TestTheEndpoint:
    async def test_another_users_session_never_reaches_the_mailbox(self, monkeypatch):
        from app.api.public import session as endpoint
        from app.errors import SessionNotFoundError

        acted = AsyncMock()
        monkeypatch.setattr(endpoint.mail_drafts, "act_on_draft", acted)
        monkeypatch.setattr(
            endpoint, "_get_or_404", AsyncMock(side_effect=SessionNotFoundError("no"))
        )

        with pytest.raises(SessionNotFoundError):
            await endpoint.act_on_mail_draft.__wrapped__(
                request=MagicMock(),
                session_id=SESSION_ID,
                tool_use_id=CALL,
                body=_approved(),
                db=MagicMock(),
                current_user=SimpleNamespace(id=USER_ID),
            )

        acted.assert_not_awaited()

    async def test_answers_with_what_became_of_it(self, monkeypatch):
        from app.api.public import session as endpoint

        draft = _handled()
        monkeypatch.setattr(endpoint.mail_drafts, "act_on_draft", AsyncMock(return_value=draft))
        monkeypatch.setattr(endpoint, "_get_or_404", AsyncMock())

        response = await endpoint.act_on_mail_draft.__wrapped__(
            request=MagicMock(),
            session_id=SESSION_ID,
            tool_use_id=CALL,
            body=_approved(),
            db=MagicMock(),
            current_user=SimpleNamespace(id=USER_ID),
        )

        assert (response.tool_use_id, response.status) == (CALL, MailDraftStatus.DONE)
