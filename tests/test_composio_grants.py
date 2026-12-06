"""The authorization flow mailboxes and app Connectors share
(``app.services.composio_grants``).

Composio's accounts are faked: these pin which grant a return finishes,
what is refused, and that no grant is left at Composio with no row naming
it.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import AppError
from app.integrations.composio.client import ComposioUnavailableError
from app.services import composio_grants
from app.services.composio_grants import Refusals, Slot
from tests.composio_fakes import Deferred, FakeAccounts, connected_account
from tests.redis_fakes import FakeRedis

OWNER = "hkgai-office:7"


class Unavailable(AppError):
    error_type = "test_unavailable"


class Expired(AppError):
    error_type = "test_expired"


class Incomplete(AppError):
    error_type = "test_incomplete"


class Superseded(AppError):
    error_type = "test_superseded"


class FeatureRefusal(AppError):
    error_type = "test_feature_refusal"


SLOT = Slot(
    key="test:1",
    composio_user_id=OWNER,
    refusals=Refusals(
        unavailable=Unavailable, expired=Expired, incomplete=Incomplete, superseded=Superseded
    ),
)


@pytest.fixture
def accounts(monkeypatch) -> FakeAccounts:
    fake = FakeAccounts()
    monkeypatch.setattr(composio_grants, "composio_accounts", lambda: fake)
    return fake


def _db() -> MagicMock:
    return MagicMock(commit=AsyncMock(), rollback=AsyncMock())


async def _begun(redis: FakeRedis) -> str:
    return await composio_grants.begin(redis, SLOT, auth_config_id="ac_x", return_url="https://cb")


async def _finished(redis: FakeRedis) -> str:
    """Finish and record nothing but the grant's id."""
    async with composio_grants.finishing(_db(), redis, SLOT) as grant:
        await grant.ensure_awaited()
        return grant.account_id


class TestBeginning:
    async def test_links_under_the_slots_user_and_returns_the_consent_page(self, accounts):
        url = await _begun(FakeRedis())

        assert url == "https://consent"
        assert accounts.linked == [(OWNER, "ac_x", "https://cb")]

    async def test_a_second_attempt_revokes_the_first(self, accounts):
        # Finished late in another tab, the first would otherwise be a grant
        # nothing names.
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)
        accounts.accounts["ca_2"] = connected_account(OWNER)

        assert accounts.revoked == ["ca_1"]
        assert await _finished(redis) == "ca_2"

    async def test_without_composio_it_is_unavailable(self, monkeypatch):
        monkeypatch.setattr(composio_grants, "composio_accounts", lambda: None)

        with pytest.raises(Unavailable):
            await _begun(FakeRedis())


class TestFinishing:
    async def test_hands_over_the_grant_the_slot_started(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)

        assert await _finished(redis) == "ca_1"
        assert accounts.revoked == []

    async def test_a_return_with_nothing_started_has_expired(self, accounts):
        with pytest.raises(Expired):
            await _finished(FakeRedis())

    async def test_a_grant_finishes_once(self, accounts):
        # Replaying the return — a reload, a second tab — finds nothing.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)
        await _finished(redis)

        with pytest.raises(Expired):
            await _finished(redis)

    async def test_a_grant_that_cannot_be_read_is_revoked(self, accounts):
        # Its pending key is already taken: nothing could find it again.
        redis = FakeRedis()
        await _begun(redis)
        accounts.unreadable = True

        with pytest.raises(Unavailable):
            await _finished(redis)

        assert accounts.revoked == ["ca_1"]

    async def test_a_grant_reported_under_someone_else_is_refused_but_left_alone(self, accounts):
        # Composio misbehaving, not the user — and the grant is not ours.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account("hkgai-office:8")

        with pytest.raises(Unavailable):
            await _finished(redis)

        assert accounts.revoked == []

    async def test_a_declined_grant_is_refused_and_revoked(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER, active=False)

        with pytest.raises(Incomplete):
            await _finished(redis)

        assert accounts.revoked == ["ca_1"]

    async def test_whatever_the_feature_refuses_is_revoked(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)

        with pytest.raises(FeatureRefusal):
            async with composio_grants.finishing(_db(), redis, SLOT):
                raise FeatureRefusal("not of use")

        assert accounts.revoked == ["ca_1"]

    async def test_the_block_is_rolled_back_before_the_grant_is_revoked(self, accounts):
        # The block may hold a row lock; Composio answers for as long as it
        # takes, so the lock and the connection are given back first.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)
        db = _db()
        revoked_at_rollback: list[list[str]] = []
        db.rollback.side_effect = lambda: revoked_at_rollback.append(list(accounts.revoked))

        with pytest.raises(FeatureRefusal):
            async with composio_grants.finishing(db, redis, SLOT):
                raise FeatureRefusal("not of use")

        assert revoked_at_rollback == [[]]
        assert accounts.revoked == ["ca_1"]

    async def test_a_cancellation_does_not_revoke(self, accounts):
        # Not proof that nothing was recorded: revoking a grant a row names
        # would leave a mailbox or Connector that looks connected and reads
        # nothing.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)

        with pytest.raises(asyncio.CancelledError):
            async with composio_grants.finishing(_db(), redis, SLOT):
                raise asyncio.CancelledError

        assert accounts.revoked == []


class TestCommitting:
    async def test_a_failed_commit_revokes_the_grant(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)
        db = _db()
        db.commit.side_effect = RuntimeError("connection lost")

        async with composio_grants.finishing(db, redis, SLOT) as grant:
            await grant.ensure_awaited()
        with pytest.raises(RuntimeError):
            await composio_grants.commit_or_revoke(db, grant)

        assert accounts.revoked == ["ca_1"]

    async def test_a_committed_grant_is_kept(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)
        db = _db()

        async with composio_grants.finishing(db, redis, SLOT) as grant:
            await grant.ensure_awaited()
        await composio_grants.commit_or_revoke(db, grant)

        assert accounts.revoked == []


class TestWhatEndsAnAuthorization:
    async def test_a_release_while_composio_answers_lands_nothing(self, accounts):
        # The disconnect comes after the finish took its pending key; only
        # the awaited key can tell the finish.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)

        with pytest.raises(Expired):
            async with composio_grants.finishing(_db(), redis, SLOT) as grant:
                await composio_grants.release(redis, SLOT, defer=Deferred())
                await grant.ensure_awaited()

        assert accounts.revoked == ["ca_1"]

    async def test_a_newer_attempt_supersedes_one_being_finished(self, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = connected_account(OWNER)

        with pytest.raises(Superseded):
            async with composio_grants.finishing(_db(), redis, SLOT) as grant:
                await _begun(redis)
                await grant.ensure_awaited()

        assert accounts.revoked == ["ca_1"]

    async def test_a_release_before_the_return_revokes_the_grant_in_progress(self, accounts):
        # After the caller's commit: the caller holds its row locked till
        # then, and Composio answers for as long as it takes.
        redis = FakeRedis()
        await _begun(redis)
        deferred = Deferred()

        await composio_grants.release(redis, SLOT, defer=deferred)

        assert deferred.revoked == ["ca_1"]
        assert accounts.revoked == []
        with pytest.raises(Expired):
            await _finished(redis)


class TestRevoking:
    async def test_an_unreachable_composio_is_logged_not_raised(self, accounts, monkeypatch):
        async def unreachable(account_id: str) -> None:
            raise ComposioUnavailableError("down")

        monkeypatch.setattr(accounts, "revoke", unreachable)

        await composio_grants.revoke("ca_1")

    async def test_without_composio_there_is_nothing_to_revoke(self, monkeypatch):
        monkeypatch.setattr(composio_grants, "composio_accounts", lambda: None)

        await composio_grants.revoke("ca_1")
