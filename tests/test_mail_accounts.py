"""Connecting and disconnecting mailboxes (``app.services.mail.accounts``),
and what a turn is handed to read them with.

The authorizer is faked: these tests pin the rules around it — which grant a
user's return finishes, what is refused and withdrawn, what a reconnect
replaces — not Composio.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailAuthorizationIncompleteError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.protocol import MailAccess, MailProvider, PendingGrant
from app.models.mail_account import MailAccount
from app.services.mail import accounts
from app.services.session.enqueue import _resolve_mail_accounts
from tests.compiled_sql import compiled_sql
from tests.im_fakes import FakeRedis

USER_ID = 7
OWNER = accounts.external_user_id(USER_ID)


class FakeAuthorizer:
    """Offers the providers it is given; ``accesses`` is what reading a
    grant answers. Records what was revoked."""

    def __init__(self, *providers: MailProvider) -> None:
        self.providers = set(providers) or set(MailProvider)
        self.accesses: dict[str, MailAccess] = {}
        self.revoked: list[str] = []
        self.next_grant = "ca_new"

    def offers(self, provider: MailProvider) -> bool:
        return provider in self.providers

    async def begin(self, owner_id: str, provider: MailProvider, return_url: str) -> PendingGrant:
        self.began = (owner_id, provider, return_url)
        return PendingGrant(access_id=self.next_grant, authorization_url="https://consent")

    async def read(self, access_id: str) -> MailAccess:
        return self.accesses[access_id]

    async def revoke(self, access_id: str) -> None:
        self.revoked.append(access_id)


def _access(access_id: str = "ca_new", **overrides) -> MailAccess:
    fields = {
        "access_id": access_id,
        "owner_id": OWNER,
        "active": True,
        "can_read_mail": True,
        "address": "me@example.com",
    } | overrides
    return MailAccess(**fields)


@pytest.fixture
def authorizer(monkeypatch) -> FakeAuthorizer:
    fake = FakeAuthorizer()
    monkeypatch.setattr(accounts, "mail_authorizer", lambda: fake)
    monkeypatch.setattr(accounts.settings, "mail_authorization_return_url", "https://app/cb")
    return fake


def _db(existing: MailAccount | None = None) -> MagicMock:
    return MagicMock(
        scalar=AsyncMock(return_value=existing),
        add=MagicMock(),
        delete=AsyncMock(),
        flush=AsyncMock(),
    )


async def _started(redis: FakeRedis, provider: MailProvider = MailProvider.GMAIL) -> None:
    await accounts.begin_connection(redis, USER_ID, provider)


class TestBeginning:
    async def test_asks_for_a_grant_under_the_users_name_and_remembers_it(self, authorizer):
        redis = FakeRedis()

        url = await accounts.begin_connection(redis, USER_ID, MailProvider.GMAIL)

        assert url == "https://consent"
        assert authorizer.began == (OWNER, MailProvider.GMAIL, "https://app/cb?provider=GMAIL")
        assert list(redis.values.values()) == ["ca_new"]

    async def test_a_provider_not_offered_is_refused(self, authorizer):
        authorizer.providers = {MailProvider.GMAIL}

        with pytest.raises(MailProviderUnavailableError):
            await accounts.begin_connection(FakeRedis(), USER_ID, MailProvider.OUTLOOK)

    async def test_nothing_is_offered_without_an_authorizer(self, monkeypatch):
        monkeypatch.setattr(accounts, "mail_authorizer", lambda: None)

        with pytest.raises(MailProviderUnavailableError):
            await accounts.begin_connection(FakeRedis(), USER_ID, MailProvider.GMAIL)


class TestFinishing:
    async def test_records_the_grant_the_user_started(self, authorizer):
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access()
        db = _db()

        account, replaced = await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_called_once_with(account)
        assert (account.external_account_id, account.external_user_id) == ("ca_new", OWNER)
        assert account.address == "me@example.com"
        assert replaced is None
        assert authorizer.revoked == []

    async def test_a_return_with_nothing_started_has_expired(self, authorizer):
        with pytest.raises(MailAuthorizationExpiredError):
            await accounts.finish_connection(_db(), FakeRedis(), USER_ID, MailProvider.GMAIL)

    async def test_a_grant_finishes_once(self, authorizer):
        # The pending record is consumed, so replaying the return — a second
        # tab, a reload — cannot record the grant again.
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access()
        await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

        with pytest.raises(MailAuthorizationExpiredError):
            await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

    async def test_a_grant_made_for_someone_else_is_refused_and_withdrawn(self, authorizer):
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access(owner_id=accounts.external_user_id(8))
        db = _db()

        with pytest.raises(MailAuthorizationIncompleteError):
            await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_not_called()
        assert authorizer.revoked == ["ca_new"]

    async def test_a_declined_grant_is_refused_and_withdrawn(self, authorizer):
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access(active=False)

        with pytest.raises(MailAuthorizationIncompleteError):
            await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

        assert authorizer.revoked == ["ca_new"]

    async def test_a_grant_without_the_mail_permission_is_refused_and_withdrawn(self, authorizer):
        # The consent page lets the user untick the mail permission and still
        # finish: the grant is active, and reads nothing.
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access(can_read_mail=False)
        db = _db()

        with pytest.raises(MailScopeMissingError):
            await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_not_called()
        assert authorizer.revoked == ["ca_new"]

    async def test_a_reconnect_replaces_the_grant_in_place(self, authorizer):
        # In place, so the sessions that had the mailbox on keep it; the old
        # grant goes back to the caller to withdraw after the commit.
        redis = FakeRedis()
        await _started(redis)
        authorizer.accesses["ca_new"] = _access(address="new@example.com")
        existing = MailAccount(
            id=3,
            user_id=USER_ID,
            provider=MailProvider.GMAIL,
            external_account_id="ca_old",
            external_user_id=OWNER,
            address="old@example.com",
        )
        db = _db(existing)

        account, replaced = await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        assert account is existing
        assert (account.external_account_id, account.address) == ("ca_new", "new@example.com")
        assert replaced == "ca_old"
        db.add.assert_not_called()
        assert authorizer.revoked == []


class TestDisconnecting:
    async def test_forgets_the_mailbox_and_hands_back_its_grant(self):
        account = MailAccount(id=3, user_id=USER_ID, external_account_id="ca_old")
        db = _db()

        assert await accounts.disconnect(db, account) == "ca_old"
        db.delete.assert_awaited_once_with(account)

    async def test_withdrawing_tolerates_a_missing_grant(self, authorizer):
        await accounts.withdraw(None)

        assert authorizer.revoked == []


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

        snapshot = await _resolve_mail_accounts(db, USER_ID, session_id=uuid.uuid4())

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

        await _resolve_mail_accounts(db, USER_ID, session_id=uuid.uuid4())

        sql = compiled_sql(db.execute.await_args.args[0])
        assert "JOIN session_mail_account" in sql
        assert f"mail_account.user_id = {USER_ID}" in sql
