"""Connecting and disconnecting mailboxes (``app.services.mail.accounts``),
and what a turn is handed to read them with.

The flow itself is :mod:`app.services.composio_grants`' and is tested
there; these pin what is mail's own — the grant must cover the mailbox, one
mailbox per provider replaced in place, retired grants revoked after the
commit — and that a disconnect ends a reconnect in progress. Row locks are
the database's, and :mod:`tests.test_composio_grants_database` races them.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailConnectionSupersededError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.protocol import MailProvider
from app.models.mail_account import MailAccount
from app.models.session_turn import SessionTurn
from app.services import composio_grants
from app.services.composio import composio_user_id
from app.services.mail import accounts
from app.services.session import enqueue
from tests.compiled_sql import compiled_sql
from tests.composio_fakes import FakeAccounts, connected_account
from tests.redis_fakes import FakeRedis

USER_ID = 7
OWNER = composio_user_id(USER_ID)
MAIL_SCOPE = "https://mail.google.com/"


@pytest.fixture
def composio(monkeypatch) -> FakeAccounts:
    fake = FakeAccounts()
    monkeypatch.setattr(composio_grants, "composio_accounts", lambda: fake)
    monkeypatch.setattr(accounts, "auth_config_id", lambda provider: f"ac_{provider.value.lower()}")
    monkeypatch.setattr(accounts.settings, "mail_authorization_return_url", "https://app/cb")
    monkeypatch.setattr(accounts, "release_connection", AsyncMock())
    return fake


def _mailbox_grant(**data: object) -> object:
    return connected_account(
        OWNER, data={"scope": MAIL_SCOPE, "displayName": "me@example.com"} | data
    )


def _db(existing: MailAccount | None = None, flush_error: Exception | None = None) -> MagicMock:
    return MagicMock(
        scalar=AsyncMock(return_value=existing),
        add=MagicMock(),
        flush=AsyncMock(side_effect=flush_error),
        commit=AsyncMock(),
    )


class Deferred(list):
    """A :data:`~app.services.deferred.Defer` that keeps what it was
    handed; ``revoked`` is the grants it would revoke after the response."""

    def __call__(self, fn: object, *args: object) -> None:
        self.append((fn, *args))

    @property
    def revoked(self) -> list[str]:
        assert all(call[0] is composio_grants.revoke for call in self)
        return [call[1] for call in self]


async def _finish(db: MagicMock, redis: FakeRedis) -> tuple[MailAccount, Deferred]:
    deferred = Deferred()
    account = await accounts.finish_connection(
        db, redis, USER_ID, MailProvider.GMAIL, defer=deferred
    )
    return account, deferred


async def _disconnect(db: MagicMock, redis: FakeRedis) -> Deferred:
    deferred = Deferred()
    await accounts.disconnect(db, redis, USER_ID, 3, defer=deferred)
    return deferred


def _deleting(row: tuple[MailProvider, str] | None) -> MagicMock:
    """A session whose ``DELETE … RETURNING`` answers ``row``."""
    result = MagicMock(one_or_none=MagicMock(return_value=row))
    return MagicMock(execute=AsyncMock(return_value=result))


async def _begun(redis: FakeRedis) -> None:
    await accounts.begin_connection(MagicMock(), redis, USER_ID, MailProvider.GMAIL)


def _existing(account_id: str = "ca_old") -> MailAccount:
    return MailAccount(
        id=3,
        user_id=USER_ID,
        provider=MailProvider.GMAIL,
        external_account_id=account_id,
        external_user_id=OWNER,
        address="old@example.com",
    )


class TestBeginning:
    async def test_starts_a_grant_on_the_providers_config_and_return_page(self, composio):
        url = await accounts.begin_connection(
            MagicMock(), FakeRedis(), USER_ID, MailProvider.OUTLOOK
        )

        assert url == "https://consent"
        assert composio.linked == [(OWNER, "ac_outlook", "https://app/cb?provider=OUTLOOK")]

    async def test_a_provider_not_offered_is_refused(self, composio, monkeypatch):
        monkeypatch.setattr(accounts, "auth_config_id", lambda provider: None)

        with pytest.raises(MailProviderUnavailableError):
            await accounts.begin_connection(MagicMock(), FakeRedis(), USER_ID, MailProvider.GMAIL)

        assert composio.linked == []


class TestFinishing:
    async def test_records_the_grant_the_user_started(self, composio):
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant()
        db = _db()

        account, deferred = await _finish(db, redis)

        db.add.assert_called_once_with(account)
        db.commit.assert_awaited_once()
        assert (account.external_account_id, account.external_user_id) == ("ca_1", OWNER)
        assert account.address == "me@example.com"
        assert deferred == []
        assert composio.revoked == []

    async def test_a_grant_without_the_mail_permission_is_refused_and_revoked(self, composio):
        # The consent page lets the user untick the mail permission and still
        # finish: the grant is active, and reads nothing.
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant(scope="openid")
        db = _db()

        with pytest.raises(MailScopeMissingError):
            await _finish(db, redis)

        db.add.assert_not_called()
        assert composio.revoked == ["ca_1"]

    async def test_a_reconnect_replaces_the_grant_in_place(self, composio):
        # In place, so the sessions that had the mailbox on keep it; the old
        # grant is revoked after the commit, not before.
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant(displayName="new@example.com")
        existing = _existing()
        db = _db(existing)

        account, deferred = await _finish(db, redis)

        assert account is existing
        assert (account.external_account_id, account.address) == ("ca_1", "new@example.com")
        db.add.assert_not_called()
        assert deferred.revoked == ["ca_old"]
        assert composio.revoked == []

    async def test_a_reconnect_clears_a_lost_grants_mark(self, composio):
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant()
        existing = _existing()
        existing.access_lost = True

        account, _ = await _finish(_db(existing), redis)

        assert account.access_lost is False

    async def test_a_finish_beaten_by_a_concurrent_one_revokes_its_grant(self, composio):
        # With no row yet there is nothing to lock, so two finishes can both
        # insert; the second runs into the one-per-provider rule.
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant()
        conflict = IntegrityError(
            "INSERT", {}, Exception('violates "uq_mail_account_user_id_provider"')
        )

        with pytest.raises(MailConnectionSupersededError):
            await _finish(_db(flush_error=conflict), redis)

        assert composio.revoked == ["ca_1"]


class TestDisconnecting:
    async def test_revokes_the_grant_the_deleted_row_named_after_the_commit(self, composio):
        # Read off the deleted row itself: a reconnect that replaced the
        # grant meanwhile must not leave its new grant behind.
        db = _deleting((MailProvider.GMAIL, "ca_now"))

        deferred = await _disconnect(db, FakeRedis())

        assert deferred.revoked == ["ca_now"]
        assert composio.revoked == []
        sql = compiled_sql(db.execute.await_args.args[0])
        assert sql.startswith("DELETE FROM mail_account")
        assert f"mail_account.user_id = {USER_ID}" in sql

    async def test_ends_a_reconnect_in_progress(self, composio):
        # The user started a reconnect, then disconnected while at the
        # provider: that grant is revoked now, and coming back connects
        # nothing.
        redis = FakeRedis()
        await _begun(redis)
        composio.accounts["ca_1"] = _mailbox_grant()

        await _disconnect(_deleting((MailProvider.GMAIL, "ca_old")), redis)

        assert composio.revoked == ["ca_1"]
        with pytest.raises(MailAuthorizationExpiredError):
            await _finish(_db(), redis)

    async def test_someone_elses_mailbox_is_not_found(self, composio):
        with pytest.raises(MailAccountNotFoundError):
            await _disconnect(_deleting(None), FakeRedis())


class TestOwnership:
    async def test_every_id_must_be_the_users(self):
        result = MagicMock(scalars=lambda: [1])
        db = MagicMock(execute=AsyncMock(return_value=result))

        with pytest.raises(MailAccountNotFoundError):
            await accounts.require_owned(db, USER_ID, [1, 2])

    async def test_an_empty_pick_reads_nothing(self):
        db = MagicMock(execute=AsyncMock())

        assert await accounts.require_owned(db, USER_ID, []) == []
        db.execute.assert_not_awaited()


class TestWhatATurnIsHanded:
    async def test_the_snapshot_carries_what_the_worker_reads_with(self):
        result = MagicMock()
        result.all.return_value = [(3, MailProvider.GMAIL, "ca_x", OWNER)]
        db = MagicMock(execute=AsyncMock(return_value=result))

        snapshot = await enqueue._resolve_mail_accounts(db, USER_ID, session_id=uuid.uuid4())

        assert snapshot == [
            {
                "id": 3,
                "provider": "GMAIL",
                "external_account_id": "ca_x",
                "external_user_id": OWNER,
            }
        ]

    async def test_only_the_users_own_mailboxes_are_ever_joined(self):
        # Without the user filter a switch row pointing at a neighbour's
        # mailbox (ids are small integers) would hand the worker their mail.
        result = MagicMock()
        result.all.return_value = []
        db = MagicMock(execute=AsyncMock(return_value=result))

        await enqueue._resolve_mail_accounts(db, USER_ID, session_id=uuid.uuid4())

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "JOIN session_mail_account" in sql
        assert f"mail_account.user_id = {USER_ID}" in sql

    async def test_the_enqueue_writes_it_onto_the_turn(self, run_enqueue, monkeypatch):
        snapshot = [{"id": 3, "provider": "GMAIL"}]

        async def resolved(*_args: object) -> list[dict[str, object]]:
            return snapshot

        monkeypatch.setattr(enqueue, "_resolve_mail_accounts", resolved)
        turns: list[SessionTurn] = []

        def recorded(**fields: object) -> SessionTurn:
            turns.append(SessionTurn(**fields))
            return turns[-1]

        monkeypatch.setattr(enqueue, "SessionTurn", recorded)

        await run_enqueue(AsyncMock())

        assert turns[0].mail_accounts == snapshot


async def test_a_lost_grant_marks_only_the_mailbox_still_holding_it():
    # Fenced on the grant: a mailbox reconnected since holds another one.
    db = MagicMock(execute=AsyncMock())

    await accounts.mark_access_lost(db, "ca_1")

    sql = compiled_sql(db.execute.await_args.args[0])
    assert sql.startswith("UPDATE mail_account SET access_lost=true")
    assert "WHERE mail_account.external_account_id = 'ca_1'" in sql
