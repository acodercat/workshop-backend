"""Connecting and claiming chat accounts, and the credential's seal."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import IntegrityError

from app.errors import ImAccountTakenError
from app.integrations.im.protocol import ChannelUnavailable, Connected, Platform
from app.models.im_account import ImAccountStatus, ImChannelFault
from app.services.im import accounts, credentials
from app.services.im.platforms import PlatformNotOffered
from tests.compiled_sql import compiled_sql
from tests.redis_fakes import FakeRedis


@pytest.fixture(autouse=True)
def _key(monkeypatch) -> None:
    monkeypatch.setattr(
        credentials.settings, "im_credential_encryption_key", Fernet.generate_key().decode()
    )
    credentials._cipher.cache_clear()
    yield
    credentials._cipher.cache_clear()


class TestCredential:
    def test_opens_to_what_was_sealed(self) -> None:
        sealed = credentials.seal({"bot_id": "b", "secret": "s"})

        assert "secret" not in sealed
        assert credentials.unseal(sealed) == {"bot_id": "b", "secret": "s"}

    def test_a_damaged_value_does_not_open(self) -> None:
        with pytest.raises(credentials.CredentialUnreadable):
            credentials.unseal("not-a-token")

    def test_a_value_sealed_under_another_key_does_not_open(self, monkeypatch) -> None:
        sealed = credentials.seal({"token": "t"})
        monkeypatch.setattr(
            credentials.settings, "im_credential_encryption_key", Fernet.generate_key().decode()
        )
        credentials._cipher.cache_clear()

        with pytest.raises(credentials.CredentialUnreadable):
            credentials.unseal(sealed)

    def test_an_unset_key_is_the_deployments_fault_not_the_rows(self, monkeypatch) -> None:
        monkeypatch.setattr(credentials.settings, "im_credential_encryption_key", "")
        credentials._cipher.cache_clear()

        with pytest.raises(RuntimeError):
            credentials.seal({"token": "t"})


def _db(*answers) -> MagicMock:
    """Answers each read in turn: the account's holder, then the user's
    account on the platform."""
    results = [SimpleNamespace(scalar_one_or_none=lambda row=row: row) for row in answers]
    return MagicMock(
        execute=AsyncMock(side_effect=results),
        add=MagicMock(),
        delete=AsyncMock(),
        flush=AsyncMock(),
    )


def _connected(account_id: str = "bot-1", owner_id: str | None = "owner-1") -> Connected:
    return Connected(credential={"token": "new"}, account_id=account_id, owner_id=owner_id)


def _row(**overrides) -> SimpleNamespace:
    row = {
        "user_id": 7,
        "platform": Platform.WECOM,
        "external_account_id": "bot-1",
        "owner_external_id": "claimed",
        "encrypted_credential": "old",
        "receive_cursor": "cursor",
        "status": ImAccountStatus.REAUTH_REQUIRED,
        "channel_fault": ImChannelFault.AUTH_EXPIRED,
    }
    return SimpleNamespace(**(row | overrides))


class TestConnect:
    async def _connection(self, db, connected=None, redis=None):
        return await accounts.connect(
            db,
            redis or FakeRedis(),
            user_id=7,
            platform=Platform.WECOM,
            connected=connected or _connected(),
        )

    async def _connect(self, db, connected=None, redis=None):
        return (await self._connection(db, connected, redis)).account

    async def test_a_first_connection_adds_the_account_with_its_owner(self) -> None:
        db = _db(None, None)

        account = await self._connect(db)

        db.add.assert_called_once_with(account)
        assert account.external_account_id == "bot-1"
        assert account.owner_external_id == "owner-1"
        assert credentials.unseal(account.encrypted_credential) == {"token": "new"}

    async def test_a_first_connection_puts_no_credential_out_of_use(self) -> None:
        assert (await self._connection(_db(None, None))).replaced is None

    async def test_the_credential_a_connection_replaces_is_handed_back(self) -> None:
        # For the platform to be let go of: of the account's own before, and
        # of the account another one takes the place of.
        again = await self._connection(_db(_row(encrypted_credential="mine-before")))
        another = await self._connection(
            _db(None, _row(id=4, external_account_id="bot-old", encrypted_credential="the-old-one"))
        )

        assert again.replaced == accounts.StaleCredential(Platform.WECOM, "mine-before")
        assert another.replaced == accounts.StaleCredential(Platform.WECOM, "the-old-one")

    async def test_an_account_whose_owner_is_unknown_waits_to_be_claimed(self) -> None:
        account = await self._connect(_db(None, None), _connected(owner_id=None))

        assert account.owner_external_id is None

    async def test_connecting_the_same_account_again_brings_it_back(self) -> None:
        mine = _row()
        db = _db(mine)

        assert await self._connect(db, _connected(owner_id=None)) is mine

        db.add.assert_not_called()
        assert credentials.unseal(mine.encrypted_credential) == {"token": "new"}
        assert mine.status is ImAccountStatus.ACTIVE
        assert mine.channel_fault is None
        # The old credential's position in the feed means nothing to the new one.
        assert mine.receive_cursor is None
        # Connecting did not say who owns it, so the claim stands.
        assert mine.owner_external_id == "claimed"

    async def test_an_account_connected_to_someone_else_is_refused(self) -> None:
        # An account answers one person: it is not shared.
        with pytest.raises(ImAccountTakenError):
            await self._connect(_db(_row(user_id=8)))

    async def test_an_account_another_user_connects_at_the_same_moment_is_refused(
        self,
    ) -> None:
        # Both read no holder; the database lets one of them in. The other
        # gets the same refusal as a read would have given, not a bare 409.
        db = _db(None, None)
        db.flush.side_effect = IntegrityError(
            "INSERT", {}, Exception('violates unique constraint "uq_im_account_platform_account"')
        )

        with pytest.raises(ImAccountTakenError):
            await self._connect(db)

    async def test_another_violation_is_left_as_it_is(self) -> None:
        db = _db(None, None)
        db.flush.side_effect = IntegrityError(
            "INSERT", {}, Exception('violates unique constraint "uq_im_account_user_id_platform"')
        )

        with pytest.raises(IntegrityError):
            await self._connect(db)

    async def test_another_account_on_the_platform_replaces_the_old_one(self) -> None:
        # One account per platform; a WeCom scan always creates a new bot, so
        # reconnecting one whose credential expired is connecting another.
        old = _row(id=4, external_account_id="bot-old")
        db = _db(None, old)
        redis = FakeRedis()
        await accounts.issue_claim_code(redis, 4)

        account = await self._connect(db, redis=redis)

        db.delete.assert_awaited_once_with(old)
        # Its claim code goes with it, as on a disconnect.
        assert not [key for key in redis.values if key.endswith(":4")]
        db.add.assert_called_once_with(account)
        assert account.external_account_id == "bot-1"


def _another(code: str) -> str:
    """A code-shaped guess that is not ``code``."""
    return "000000" if code != "000000" else "111111"


class TestClaim:
    async def test_the_code_is_six_digits_and_redeems_once(self) -> None:
        redis = FakeRedis()

        code = await accounts.issue_claim_code(redis, 5)

        assert len(code) == 6 and code.isdigit()
        assert await accounts.redeem_claim_code(redis, 5, f" {code} ")
        assert not await accounts.redeem_claim_code(redis, 5, code)

    async def test_a_wrong_guess_is_not_the_code(self) -> None:
        redis = FakeRedis()
        code = await accounts.issue_claim_code(redis, 5)

        assert not await accounts.redeem_claim_code(redis, 5, "帮我写周报")
        assert await accounts.redeem_claim_code(redis, 5, code)

    async def test_too_many_wrong_guesses_spend_the_code(self) -> None:
        # Six digits are only as strong as the tries allowed against them.
        redis = FakeRedis()
        code = await accounts.issue_claim_code(redis, 5)

        for _ in range(5):
            assert not await accounts.redeem_claim_code(redis, 5, _another(code))

        assert not await accounts.redeem_claim_code(redis, 5, code)

    async def test_a_new_code_starts_its_own_count_of_misses(self) -> None:
        redis = FakeRedis()
        old = await accounts.issue_claim_code(redis, 5)
        for _ in range(4):
            await accounts.redeem_claim_code(redis, 5, _another(old))

        code = await accounts.issue_claim_code(redis, 5)
        for _ in range(4):
            await accounts.redeem_claim_code(redis, 5, _another(code))

        assert await accounts.redeem_claim_code(redis, 5, code)

    async def test_a_message_that_is_not_a_code_is_no_guess(self) -> None:
        # A greeting sent before the code must not use up its tries.
        redis = FakeRedis()
        code = await accounts.issue_claim_code(redis, 5)

        for _ in range(10):
            assert not await accounts.redeem_claim_code(redis, 5, "你好，在吗")

        assert await accounts.redeem_claim_code(redis, 5, code)

    async def test_no_code_no_claim(self) -> None:
        assert not await accounts.redeem_claim_code(FakeRedis(), 5, "123456")


async def test_an_account_without_an_owner_gets_a_claim_code() -> None:
    redis = FakeRedis()

    connection = await accounts.connect(
        _db(None, None),
        redis,
        user_id=7,
        platform=Platform.WECOM,
        connected=_connected(owner_id=None),
    )

    assert connection.claim_code is not None
    assert redis.values[f"im:claim:{connection.account.id}"] == connection.claim_code


async def test_an_account_whose_owner_is_known_needs_no_claim_code() -> None:
    connection = await accounts.connect(
        _db(None, None), FakeRedis(), user_id=7, platform=Platform.WEIXIN, connected=_connected()
    )

    assert connection.claim_code is None


async def test_the_gateway_is_told_on_its_channel() -> None:
    redis = FakeRedis()

    await accounts.notify_accounts_changed(redis)

    assert redis.published == [("im:accounts", "")]


async def test_a_gateway_that_cannot_be_told_is_not_an_error() -> None:
    # After the commit: the change stands, and the gateway reconciles soon.
    redis = MagicMock(publish=AsyncMock(side_effect=ConnectionError("down")))

    await accounts.notify_accounts_changed(redis)


class _CapturingDb:
    statement = None

    async def execute(self, statement) -> None:
        self.statement = statement


@pytest.mark.parametrize(
    "write",
    [
        lambda db: accounts.require_reauthorization(db, 5, "sealed", ImChannelFault.AUTH_EXPIRED),
        lambda db: accounts.record_channel_fault(db, 5, "sealed", ImChannelFault.UNAVAILABLE),
    ],
)
async def test_the_gateways_writes_name_the_credential_they_ran_under(write) -> None:
    # A channel whose credential the user has since replaced must not mark
    # the reconnected account as needing reconnecting.
    db = _CapturingDb()

    await write(db)

    assert "im_account.encrypted_credential = 'sealed'" in compiled_sql(db.statement)


class TestRelease:
    @pytest.fixture
    def released(self, monkeypatch) -> list:
        """What the platform was asked to let go of."""
        seen: list = []

        async def release(credential) -> None:
            seen.append(credential)

        monkeypatch.setattr(
            accounts, "spec_for", lambda _platform: SimpleNamespace(release=release)
        )
        return seen

    async def test_the_platform_lets_go_of_the_opened_credential(self, released) -> None:
        stale = accounts.StaleCredential(Platform.WECOM, credentials.seal({"session": "s-1"}))

        await accounts.release(stale)

        assert released == [{"session": "s-1"}]

    async def test_nothing_put_out_of_use_is_nothing_to_release(self, released) -> None:
        await accounts.release(None)

        assert released == []

    async def test_a_disconnected_accounts_credential_is_handed_back(self) -> None:
        row = _row(id=5, encrypted_credential="sealed")

        stale = await accounts.disconnect_account(_db(), FakeRedis(), row)

        assert stale == accounts.StaleCredential(Platform.WECOM, "sealed")

    async def test_a_platform_that_cannot_be_told_is_not_an_error(self, monkeypatch) -> None:
        # The account is gone on our side either way.
        async def out_of_reach(_credential) -> None:
            raise ChannelUnavailable("down")

        monkeypatch.setattr(
            accounts, "spec_for", lambda _platform: SimpleNamespace(release=out_of_reach)
        )

        await accounts.release(
            accounts.StaleCredential(Platform.WECOM, credentials.seal({"session": "s-1"}))
        )

    async def test_a_platform_no_longer_offered_is_not_an_error(self, monkeypatch) -> None:
        # WhatsApp unbound after its bridge was taken out of the config: the
        # account is deleted and committed, and the answer must not be a 500.
        def not_offered(platform):
            raise PlatformNotOffered(platform)

        monkeypatch.setattr(accounts, "spec_for", not_offered)

        await accounts.release(
            accounts.StaleCredential(Platform.WHATSAPP, credentials.seal({"session": "s-1"}))
        )

    async def test_a_credential_that_will_not_open_is_not_an_error(self, released) -> None:
        await accounts.release(accounts.StaleCredential(Platform.WECOM, "not-a-sealed-value"))

        assert released == []
