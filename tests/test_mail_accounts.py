"""Connecting and disconnecting mailboxes (``app.services.mail.accounts``),
and what a turn is handed to read them with.

The authorizer is faked: these tests pin the rules around it — which grant a
user's return finishes, what is refused, and that no grant is left at the
authorizer with no row naming it — not Composio.
"""

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import IntegrityError

from app.errors import (
    MailAccountNotFoundError,
    MailAuthorizationExpiredError,
    MailAuthorizationIncompleteError,
    MailConnectionSupersededError,
    MailProviderUnavailableError,
    MailScopeMissingError,
)
from app.integrations.mail.protocol import (
    MailAuthorizerError,
    MailGrant,
    MailProvider,
    PendingGrant,
)
from app.models.mail_account import MailAccount
from app.models.session_turn import SessionTurn
from app.services.mail import accounts
from app.services.mail.deployment import authorizer_user_id
from app.services.session import enqueue
from tests.compiled_sql import compiled_sql
from tests.redis_fakes import FakeRedis

USER_ID = 7
OWNER = authorizer_user_id(USER_ID)


class FakeAuthorizer:
    """Offers every provider. ``grants`` is what reading a grant answers;
    ``unreadable`` makes reading fail. Each ``begin`` hands out a new grant
    id. Records what was revoked."""

    def __init__(self) -> None:
        self.grants: dict[str, MailGrant] = {}
        self.unreadable = False
        self.revoked: list[str] = []
        self.begun: list[tuple[str, MailProvider, str]] = []

    def offers(self, provider: MailProvider) -> bool:
        return True

    async def begin(self, owner_id: str, provider: MailProvider, return_url: str) -> PendingGrant:
        self.begun.append((owner_id, provider, return_url))
        return PendingGrant(grant_id=f"ca_{len(self.begun)}", authorization_url="https://consent")

    async def read(self, grant_id: str) -> MailGrant:
        if self.unreadable:
            raise MailAuthorizerError("down")
        return self.grants[grant_id]

    async def revoke(self, grant_id: str) -> None:
        self.revoked.append(grant_id)


def _grant(**overrides) -> MailGrant:
    fields = {
        "owner_id": OWNER,
        "active": True,
        "can_read_mail": True,
        "address": "me@example.com",
    } | overrides
    return MailGrant(**fields)


@pytest.fixture
def authorizer(monkeypatch) -> FakeAuthorizer:
    fake = FakeAuthorizer()
    monkeypatch.setattr(accounts, "mail_authorizer", lambda: fake)
    monkeypatch.setattr(accounts.settings, "mail_authorization_return_url", "https://app/cb")
    return fake


def _db(existing: MailAccount | None = None, flush_error: Exception | None = None) -> MagicMock:
    return MagicMock(
        scalar=AsyncMock(return_value=existing),
        add=MagicMock(),
        flush=AsyncMock(side_effect=flush_error),
    )


async def _begun(redis: FakeRedis, provider: MailProvider = MailProvider.GMAIL) -> None:
    await accounts.begin_connection(redis, USER_ID, provider)


class TestBeginning:
    async def test_asks_for_a_grant_under_the_users_name_and_remembers_it(self, authorizer):
        redis = FakeRedis()

        url = await accounts.begin_connection(redis, USER_ID, MailProvider.GMAIL)

        assert url == "https://consent"
        assert authorizer.begun == [(OWNER, MailProvider.GMAIL, "https://app/cb?provider=GMAIL")]
        assert list(redis.values.values()) == ["ca_1"]

    async def test_a_second_attempt_revokes_the_first(self, authorizer):
        # Finished late in another tab, the first would otherwise become a
        # grant no row names: access the user can neither see nor end.
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)

        assert list(redis.values.values()) == ["ca_2"]
        assert authorizer.revoked == ["ca_1"]

    async def test_a_provider_not_offered_is_refused(self, authorizer, monkeypatch):
        monkeypatch.setattr(authorizer, "offers", lambda provider: False)

        with pytest.raises(MailProviderUnavailableError):
            await accounts.begin_connection(FakeRedis(), USER_ID, MailProvider.OUTLOOK)

    async def test_nothing_is_offered_without_an_authorizer(self, monkeypatch):
        monkeypatch.setattr(accounts, "mail_authorizer", lambda: None)

        with pytest.raises(MailProviderUnavailableError):
            await accounts.begin_connection(FakeRedis(), USER_ID, MailProvider.GMAIL)


class TestFinishing:
    async def test_records_the_grant_the_user_started(self, authorizer):
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant()
        db = _db()

        account, replaced = await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_called_once_with(account)
        assert (account.external_account_id, account.external_user_id) == ("ca_1", OWNER)
        assert account.address == "me@example.com"
        assert replaced is None
        assert authorizer.revoked == []

    async def test_a_return_with_nothing_started_has_expired(self, authorizer):
        with pytest.raises(MailAuthorizationExpiredError):
            await accounts.finish_connection(_db(), FakeRedis(), USER_ID, MailProvider.GMAIL)

    async def test_a_grant_finishes_once(self, authorizer):
        # The pending record is taken, so replaying the return — a reload,
        # a second tab — cannot record the grant again.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant()
        await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

        with pytest.raises(MailAuthorizationExpiredError):
            await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

    async def test_a_grant_that_cannot_be_read_is_revoked(self, authorizer):
        # Its pending record is already taken: unrevoked, nothing could ever
        # find it again.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.unreadable = True

        with pytest.raises(MailProviderUnavailableError):
            await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

        assert authorizer.revoked == ["ca_1"]

    async def test_a_grant_reported_under_someone_else_is_refused_but_left_alone(self, authorizer):
        # The id came from this user's own ``begin``: an authorizer that
        # answers for someone else is misbehaving, and the grant is not ours
        # to revoke.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant(owner_id=authorizer_user_id(8))
        db = _db()

        with pytest.raises(MailProviderUnavailableError):
            await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_not_called()
        assert authorizer.revoked == []

    async def test_a_declined_grant_is_refused_and_revoked(self, authorizer):
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant(active=False)

        with pytest.raises(MailAuthorizationIncompleteError):
            await accounts.finish_connection(_db(), redis, USER_ID, MailProvider.GMAIL)

        assert authorizer.revoked == ["ca_1"]

    async def test_a_grant_without_the_mail_permission_is_refused_and_revoked(self, authorizer):
        # The consent page lets the user untick the mail permission and still
        # finish: the grant is active, and reads nothing.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant(can_read_mail=False)
        db = _db()

        with pytest.raises(MailScopeMissingError):
            await accounts.finish_connection(db, redis, USER_ID, MailProvider.GMAIL)

        db.add.assert_not_called()
        assert authorizer.revoked == ["ca_1"]

    async def test_a_reconnect_replaces_the_grant_in_place(self, authorizer):
        # In place, so the sessions that had the mailbox on keep it; the old
        # grant goes back to the caller to revoke after the commit.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant(address="new@example.com")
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
        assert (account.external_account_id, account.address) == ("ca_1", "new@example.com")
        assert replaced == "ca_old"
        db.add.assert_not_called()
        assert authorizer.revoked == []

    async def test_a_finish_beaten_by_a_concurrent_one_revokes_its_grant(self, authorizer):
        # With no row yet there is nothing to lock, so two finishes can both
        # insert; the second runs into the one-per-provider rule.
        redis = FakeRedis()
        await _begun(redis)
        authorizer.grants["ca_1"] = _grant()
        conflict = IntegrityError(
            "INSERT", {}, Exception('violates "uq_mail_account_user_id_provider"')
        )

        with pytest.raises(MailConnectionSupersededError):
            await accounts.finish_connection(
                _db(flush_error=conflict), redis, USER_ID, MailProvider.GMAIL
            )

        assert authorizer.revoked == ["ca_1"]


class TestDisconnecting:
    async def test_hands_back_the_grant_the_deleted_row_named(self):
        # Read off the deleted row itself: a reconnect that replaced the
        # grant meanwhile must not leave its new grant behind.
        db = MagicMock(scalar=AsyncMock(return_value="ca_now"))

        assert await accounts.disconnect(db, USER_ID, 3) == "ca_now"
        sql = compiled_sql(db.scalar.await_args.args[0])
        assert sql.startswith("DELETE FROM mail_account")
        assert f"mail_account.user_id = {USER_ID}" in sql
        assert "RETURNING mail_account.external_account_id" in sql

    async def test_someone_elses_mailbox_is_not_found(self):
        db = MagicMock(scalar=AsyncMock(return_value=None))

        with pytest.raises(MailAccountNotFoundError):
            await accounts.disconnect(db, USER_ID, 3)

    async def test_revoking_tolerates_no_grant(self, authorizer):
        await accounts.revoke(None)

        assert authorizer.revoked == []

    async def test_revoking_tolerates_an_unreachable_authorizer(self, authorizer, monkeypatch):
        # The row is already gone; a failed revoke is logged, not raised.
        async def unreachable(grant_id: str) -> None:
            raise MailAuthorizerError("down")

        monkeypatch.setattr(authorizer, "revoke", unreachable)

        await accounts.revoke("ca_1")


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
