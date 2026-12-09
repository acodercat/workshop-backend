"""The mailbox endpoints: what they return, what they commit, and that a
grant is revoked only once nothing can still name it.

The services are replaced; their own rules are tested beside them
(``test_mail_accounts``). Rate-limited endpoints are called through
``__wrapped__``, past the limiter, as in ``test_im_api``.
"""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks

from app.api.public import mail as endpoint, session as session_endpoint
from app.errors import MailAccountNotFoundError
from app.integrations.mail.protocol import MailProvider
from app.schemas.mail import MailAccountCreate
from app.schemas.session import MessageCreate, SessionCreate
from app.services import composio_grants
from tests.compiled_sql import compiled_sql

USER = SimpleNamespace(id=7, name="Owner")


def _account(**overrides: object) -> SimpleNamespace:
    row = {
        "id": 3,
        "provider": MailProvider.GMAIL,
        "address": "me@example.com",
        "external_account_id": "ca_new",
        "access_lost": False,
        "created_at": datetime(2026, 12, 5, tzinfo=UTC),
    }
    return SimpleNamespace(**(row | overrides))


@pytest.fixture
def events(monkeypatch) -> list[str]:
    """What happened, in order: commits and revocations."""
    happened: list[str] = []

    async def revoke(account_id: str) -> None:
        happened.append(f"revoke {account_id}")

    monkeypatch.setattr(composio_grants, "revoke", revoke)
    return happened


def _db(events: list[str], commit_error: Exception | None = None) -> MagicMock:
    def commit() -> None:
        if commit_error is not None:
            raise commit_error
        events.append("commit")

    return MagicMock(commit=AsyncMock(side_effect=commit), refresh=AsyncMock())


async def test_lists_every_offered_provider_with_the_callers_mailbox(monkeypatch) -> None:
    monkeypatch.setattr(
        endpoint, "offered_providers", lambda: (MailProvider.GMAIL, MailProvider.OUTLOOK)
    )
    monkeypatch.setattr(endpoint.accounts, "list_accounts", AsyncMock(return_value=[_account()]))

    gmail, outlook = await endpoint.list_mail_accounts(db=None, current_user=USER)

    assert gmail.provider is MailProvider.GMAIL
    assert gmail.account is not None and gmail.account.address == "me@example.com"
    assert outlook.provider is MailProvider.OUTLOOK and outlook.account is None


async def test_a_mailbox_whose_grant_was_lost_says_so(monkeypatch) -> None:
    monkeypatch.setattr(endpoint, "offered_providers", lambda: (MailProvider.GMAIL,))
    monkeypatch.setattr(
        endpoint.accounts, "list_accounts", AsyncMock(return_value=[_account(access_lost=True)])
    )

    (gmail,) = await endpoint.list_mail_accounts(db=None, current_user=USER)

    assert gmail.account is not None and gmail.account.access_lost is True


async def test_no_response_carries_the_authorizers_ids(monkeypatch) -> None:
    # A grant id is what the worker reads mail with; the browser never needs it.
    monkeypatch.setattr(endpoint, "offered_providers", lambda: (MailProvider.GMAIL,))
    monkeypatch.setattr(endpoint.accounts, "list_accounts", AsyncMock(return_value=[_account()]))

    listed = await endpoint.list_mail_accounts(db=None, current_user=USER)

    assert "ca_new" not in listed[0].model_dump_json()


def _retiring(grant: str, result: object = None) -> AsyncMock:
    """A service call that retires ``grant`` through the ``defer`` it is
    handed, as the real ones do."""

    async def call(*args: object, defer, **kwargs: object) -> object:
        defer(composio_grants.revoke, grant)
        return result

    return AsyncMock(side_effect=call)


async def test_a_reconnect_revokes_the_replaced_grant_after_the_response(
    monkeypatch, events
) -> None:
    monkeypatch.setattr(
        endpoint.accounts, "finish_connection", _retiring("ca_old", result=_account())
    )
    tasks = BackgroundTasks()

    await endpoint.connect_mail_account.__wrapped__(
        request=None,
        body=MailAccountCreate(provider=MailProvider.GMAIL),
        background_tasks=tasks,
        db=_db(events),
        redis=None,
        current_user=USER,
    )
    assert events == []
    await tasks()

    assert events == ["revoke ca_old"]


async def test_disconnecting_revokes_the_grant_after_the_commit(monkeypatch, events) -> None:
    monkeypatch.setattr(endpoint.accounts, "disconnect", _retiring("ca_now"))
    tasks = BackgroundTasks()

    await endpoint.disconnect_mail_account(
        mailbox_id=3, background_tasks=tasks, db=_db(events), redis=None, current_user=USER
    )
    await tasks()

    assert events == ["commit", "revoke ca_now"]


class TestSessionSwitches:
    @pytest.fixture(autouse=True)
    def _owned_session(self, monkeypatch) -> None:
        monkeypatch.setattr(session_endpoint, "_get_or_404", AsyncMock())

    async def test_switching_on_someone_elses_mailbox_is_not_found(self, monkeypatch):
        add = AsyncMock()
        monkeypatch.setattr(session_endpoint.session_mail_accounts, "add", add)
        monkeypatch.setattr(
            session_endpoint.mail_accounts,
            "get_account",
            AsyncMock(side_effect=MailAccountNotFoundError("no")),
        )
        db = MagicMock(commit=AsyncMock())

        with pytest.raises(MailAccountNotFoundError):
            await session_endpoint.add_session_mail_account.__wrapped__(
                request=None, session_id=uuid.uuid4(), account_id=3, db=db, current_user=USER
            )

        add.assert_not_awaited()
        db.commit.assert_not_awaited()

    async def test_switching_on_an_own_mailbox_commits(self, monkeypatch):
        add = AsyncMock()
        monkeypatch.setattr(session_endpoint.session_mail_accounts, "add", add)
        monkeypatch.setattr(session_endpoint.mail_accounts, "get_account", AsyncMock())
        db = MagicMock(commit=AsyncMock())
        session_id = uuid.uuid4()

        await session_endpoint.add_session_mail_account.__wrapped__(
            request=None, session_id=session_id, account_id=3, db=db, current_user=USER
        )

        add.assert_awaited_once_with(db, session_id, 3)
        db.commit.assert_awaited_once()

    async def test_switching_off_needs_no_mailbox(self, monkeypatch):
        # A mailbox disconnected in another tab is already off by cascade;
        # switching it off here must not fail.
        remove = AsyncMock()
        monkeypatch.setattr(session_endpoint.session_mail_accounts, "remove", remove)
        db = MagicMock(commit=AsyncMock())

        await session_endpoint.remove_session_mail_account.__wrapped__(
            request=None, session_id=uuid.uuid4(), account_id=3, db=db, current_user=USER
        )

        remove.assert_awaited_once()
        db.commit.assert_awaited_once()


async def test_a_new_session_starts_with_the_vetted_mailboxes(monkeypatch) -> None:
    monkeypatch.setattr(
        session_endpoint.connector_ownership, "require_owned_connectors", AsyncMock(return_value=[])
    )
    require_owned = AsyncMock(return_value=[2, 3])
    monkeypatch.setattr(session_endpoint.mail_accounts, "require_owned", require_owned)
    build = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(session_endpoint, "build_session", build)
    monkeypatch.setattr(
        session_endpoint, "_response", lambda session, _owner_name, _viewer_id: session
    )
    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())

    await session_endpoint.create_session.__wrapped__(
        request=None, body=SessionCreate(mail_accounts=[3, 2]), db=db, current_user=USER
    )

    require_owned.assert_awaited_once_with(db, USER.id, [3, 2])
    assert build.await_args.kwargs["mail_account_ids"] == [2, 3]
    assert build.await_args.kwargs["mail_conversation"] is False


async def test_a_session_started_on_the_mail_page_is_marked(monkeypatch) -> None:
    monkeypatch.setattr(
        session_endpoint.connector_ownership, "require_owned_connectors", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(session_endpoint.mail_accounts, "require_owned", AsyncMock(return_value=[]))
    build = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(session_endpoint, "build_session", build)
    monkeypatch.setattr(
        session_endpoint, "_response", lambda session, _owner_name, _viewer_id: session
    )
    db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())

    await session_endpoint.create_session.__wrapped__(
        request=None, body=SessionCreate(mail_conversation=True), db=db, current_user=USER
    )

    assert build.await_args.kwargs["mail_conversation"] is True


async def test_the_mail_page_lists_only_its_own_conversations() -> None:
    db = MagicMock(execute=AsyncMock(return_value=MagicMock()))

    await session_endpoint.list_sessions(
        page=1,
        page_size=20,
        search=None,
        project_id=None,
        mail_conversation=True,
        db=db,
        current_user=USER,
    )

    page_sql = compiled_sql(db.execute.await_args.args[0])
    assert "session.mail_conversation IS true" in page_sql


class TestMessageAboutEmails:
    """A message about ticked emails switches their mailboxes on for the
    turn and tells the agent their ids — never their subjects."""

    async def _send(self, monkeypatch, body: object) -> tuple[AsyncMock, AsyncMock]:
        session = SimpleNamespace(id=uuid.uuid4(), thinking_effort=None)
        queue, switch_on = AsyncMock(), AsyncMock()
        monkeypatch.setattr(session_endpoint, "_get_or_404", AsyncMock(return_value=session))
        monkeypatch.setattr(session_endpoint, "queue_user_message", queue)
        monkeypatch.setattr(session_endpoint.session_mail_accounts, "add", switch_on)
        await session_endpoint.create_message.__wrapped__(
            request=MagicMock(),
            session_id=session.id,
            body=body,
            db=MagicMock(),
            redis=AsyncMock(),
            current_user=USER,
        )
        return queue, switch_on

    async def test_the_mailboxes_go_on_and_the_agent_is_told_the_ids(self, monkeypatch) -> None:
        monkeypatch.setattr(
            session_endpoint.mail_accounts,
            "owned_providers",
            AsyncMock(return_value={3: MailProvider.GMAIL}),
        )
        body = MessageCreate(
            content="summarise",
            mail_messages=[{"account_id": 3, "message_id": "19b1", "subject": "Secret plan"}],
        )

        queue, switch_on = await self._send(monkeypatch, body)

        assert [call.args[2] for call in switch_on.await_args_list] == [3]
        (reminder,) = queue.await_args.kwargs["reminders"]
        assert "provider=gmail, message_id=19b1" in reminder
        assert "Secret plan" not in reminder
        assert queue.await_args.kwargs["mail_messages"] == body.mail_messages

    async def test_someone_elses_mailbox_is_not_found(self, monkeypatch) -> None:
        monkeypatch.setattr(
            session_endpoint.mail_accounts,
            "owned_providers",
            AsyncMock(side_effect=MailAccountNotFoundError("Mailbox not found")),
        )
        body = MessageCreate(
            content="hi", mail_messages=[{"account_id": 9, "message_id": "a", "subject": ""}]
        )

        with pytest.raises(MailAccountNotFoundError):
            await self._send(monkeypatch, body)

    async def test_a_plain_message_carries_no_reminders(self, monkeypatch) -> None:
        queue, switch_on = await self._send(monkeypatch, MessageCreate(content="hi"))

        assert queue.await_args.kwargs["reminders"] is None
        switch_on.assert_not_awaited()
