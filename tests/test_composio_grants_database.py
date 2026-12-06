"""Ending a Composio grant while one is being recorded: the row lock decides.

A finish writes the new grant under the row's lock and commits; a
disconnect or a delete that arrives meanwhile waits on that lock, and must
then give up the grant the row names *after* the finish — not the one it
saw before waiting, which would leave a revoked grant on a row still marked
connected. Only Postgres can show that, so these run against a scratch
database (``RUN_DB_TESTS=1``); Composio and Redis are faked.
"""

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import func, select, text

from app.api.public import mcp_server as endpoint
from app.database import AsyncSessionLocal
from app.integrations.mail.protocol import MailProvider
from app.models.mail_account import MailAccount
from app.models.mcp_server import MCPServer, MCPServerAuthType
from app.models.user import User
from app.schemas.mcp_server import ConnectorUpdate
from app.services import composio_grants
from app.services.composio import composio_user_id
from app.services.connector import composio as connector_composio
from app.services.mail import accounts as mail_accounts
from tests.composio_fakes import FakeAccounts, connected_account
from tests.conftest import requires_database
from tests.redis_fakes import FakeRedis

pytestmark = requires_database

MAIL_SCOPE = "https://mail.google.com/"


@pytest.fixture
def accounts(monkeypatch) -> FakeAccounts:
    fake = FakeAccounts()
    monkeypatch.setattr(composio_grants, "composio_accounts", lambda: fake)
    return fake


@pytest.fixture
async def user() -> AsyncIterator[User]:
    """A throwaway user; its Connectors and mailboxes cascade away with it."""
    async with AsyncSessionLocal() as db:
        name = f"grant-race-{secrets.token_hex(4)}"
        row = User(name=name, username=name)
        db.add(row)
        await db.commit()
    yield row
    async with AsyncSessionLocal() as db:
        await db.delete(await db.get(User, row.id))
        await db.commit()


async def _waiting_on_a_lock() -> None:
    """Return once another session is blocked on a row lock, so the race
    is the one under test rather than whichever task the loop ran first."""
    async with AsyncSessionLocal() as db:
        for _ in range(200):
            waiting = await db.scalar(
                select(func.count()).select_from(text("pg_locks")).where(text("NOT granted"))
            )
            if waiting:
                return
            await asyncio.sleep(0.025)
    raise AssertionError("nothing ever waited on the lock")


def _ending_while_the_finish_holds_the_lock(
    monkeypatch, ending: Callable[[], Awaitable[None]]
) -> list[asyncio.Task]:
    """Start ``ending`` once the finish has confirmed, under its row lock,
    that the grant is still awaited — and let it block on that lock before
    the finish goes on to commit. Returns where its task will be."""
    started: list[asyncio.Task] = []
    ensure_awaited = composio_grants.Grant.ensure_awaited

    async def then_let_the_ending_wait(grant: composio_grants.Grant) -> None:
        await ensure_awaited(grant)
        started.append(asyncio.create_task(ending()))
        await _waiting_on_a_lock()

    monkeypatch.setattr(composio_grants.Grant, "ensure_awaited", then_let_the_ending_wait)
    return started


class TestAnAppConnector:
    @pytest.fixture
    async def connector(self, monkeypatch, user) -> MCPServer:
        monkeypatch.setattr(connector_composio, "_toolkits", lambda: _NoTools())
        async with AsyncSessionLocal() as db:
            row = MCPServer(
                user_id=user.id,
                name="Slack",
                composio_toolkit="slack",
                auth_type=MCPServerAuthType.COMPOSIO,
                connected=False,
                tool_count=0,
            )
            db.add(row)
            await db.commit()
        return row

    async def _finish_while(
        self, monkeypatch, connector: MCPServer, accounts: FakeAccounts, ending
    ) -> BackgroundTasks:
        """Finish ``connector``'s authorization while ``ending`` — run in
        its own session — waits on the row lock; returns ``ending``'s
        background tasks, not yet run."""
        redis = FakeRedis()
        slot = connector_composio._slot(connector.id, connector.user_id)
        await composio_grants.begin(redis, slot, auth_config_id="ac", return_url="https://cb")
        accounts.accounts["ca_1"] = connected_account(composio_user_id(connector.user_id))
        tasks = BackgroundTasks()

        async def end() -> None:
            async with AsyncSessionLocal() as db:
                await ending(db, redis, tasks)

        started = _ending_while_the_finish_holds_the_lock(monkeypatch, end)
        async with AsyncSessionLocal() as db:
            await connector_composio.finish_authorization(
                db, redis, connector, defer=lambda *_call: None
            )
        await started[0]
        return tasks

    async def test_a_disconnect_waiting_on_a_finish_gives_up_its_grant(
        self, monkeypatch, accounts, connector
    ):
        async def disconnect(db, redis, tasks) -> None:
            await endpoint.update_connector.__wrapped__(
                MagicMock(),
                connector.id,
                ConnectorUpdate(connected=False),
                tasks,
                db,
                redis,
                MagicMock(id=connector.user_id),
            )

        tasks = await self._finish_while(monkeypatch, connector, accounts, disconnect)
        await tasks()

        async with AsyncSessionLocal() as db:
            row = await db.get(MCPServer, connector.id)
        assert row is not None
        assert not row.connected
        assert (row.composio_account_id, row.composio_user_id) == (None, None)
        assert accounts.revoked == ["ca_1"]

    async def test_a_delete_waiting_on_a_finish_revokes_its_grant(
        self, monkeypatch, accounts, connector
    ):
        async def delete(db, redis, tasks) -> None:
            await endpoint.delete_connector(
                connector.id, tasks, db, redis, MagicMock(id=connector.user_id)
            )

        tasks = await self._finish_while(monkeypatch, connector, accounts, delete)
        await tasks()

        async with AsyncSessionLocal() as db:
            assert await db.get(MCPServer, connector.id) is None
        assert accounts.revoked == ["ca_1"]


class _NoTools:
    async def tools(self, toolkit: str, *, read_only: bool) -> list:
        return []


class TestAMailbox:
    async def test_a_disconnect_waiting_on_a_reconnect_revokes_the_new_grant(
        self, monkeypatch, accounts, user
    ):
        owner = composio_user_id(user.id)
        async with AsyncSessionLocal() as db:
            mailbox = MailAccount(
                user_id=user.id,
                provider=MailProvider.GMAIL,
                external_account_id="ca_old",
                external_user_id=owner,
            )
            db.add(mailbox)
            await db.commit()
        redis = FakeRedis()
        monkeypatch.setattr(mail_accounts, "auth_config_id", lambda provider: "ac")
        monkeypatch.setattr(mail_accounts.settings, "mail_authorization_return_url", "https://cb")
        async with AsyncSessionLocal() as db:
            await mail_accounts.begin_connection(db, redis, user.id, MailProvider.GMAIL)
        accounts.accounts["ca_1"] = connected_account(owner, data={"scope": MAIL_SCOPE})
        tasks = BackgroundTasks()

        async def disconnect() -> None:
            async with AsyncSessionLocal() as db:
                await mail_accounts.disconnect(db, redis, user.id, mailbox.id, defer=tasks.add_task)
                await db.commit()

        retired: list[tuple] = []
        started = _ending_while_the_finish_holds_the_lock(monkeypatch, disconnect)
        async with AsyncSessionLocal() as db:
            await mail_accounts.finish_connection(
                db, redis, user.id, MailProvider.GMAIL, defer=lambda *call: retired.append(call)
            )
        await started[0]
        await tasks()

        async with AsyncSessionLocal() as db:
            assert await db.get(MailAccount, mailbox.id) is None
        # The reconnect retired the old grant; the disconnect, the new one.
        assert retired == [(composio_grants.revoke, "ca_old")]
        assert accounts.revoked == ["ca_1"]
