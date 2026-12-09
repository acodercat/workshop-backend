"""The /api/im endpoints: what they return, what they commit, and that the
gateway hears of a change only after it is committed.

The services are replaced; their own rules are tested beside them.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.public import im as endpoint
from app.integrations.im.protocol import Platform, QrExpired, QrPending
from app.models.im_account import ImAccountStatus, ImChannelFault
from app.schemas.im import ImQrLoginCreate
from app.schemas.session import SessionResponse
from app.services.im.accounts import ImConnection, StaleCredential

USER = SimpleNamespace(id=7)


def _account(**overrides) -> SimpleNamespace:
    row = {
        "id": 5,
        "platform": Platform.WECOM,
        "status": ImAccountStatus.ACTIVE,
        "channel_fault": None,
        "owner_external_id": None,
        "external_account_id": "bot-1",
        "encrypted_credential": "gAAAA-sealed",
        "created_at": datetime(2026, 12, 3, tzinfo=UTC),
    }
    return SimpleNamespace(**(row | overrides))


@pytest.fixture
def order(monkeypatch) -> tuple[MagicMock, list[str]]:
    """A database and a gateway notification that record the order they
    were used in."""
    events: list[str] = []
    db = MagicMock(commit=AsyncMock(side_effect=lambda: events.append("commit")))

    async def notify(_redis) -> None:
        events.append("notify")

    async def release(stale) -> None:
        if stale is not None:
            events.append(f"release {stale.sealed_credential}")

    monkeypatch.setattr(endpoint.accounts, "notify_accounts_changed", notify)
    monkeypatch.setattr(endpoint.accounts, "release", release)
    return db, events


async def test_lists_every_platform_with_the_callers_account(monkeypatch) -> None:
    monkeypatch.setattr(
        endpoint,
        "offered_specs",
        lambda: (
            SimpleNamespace(platform=Platform.WEIXIN),
            SimpleNamespace(platform=Platform.WECOM),
        ),
    )
    mine = _account(channel_fault=ImChannelFault.UNAVAILABLE, owner_external_id="u-1")
    monkeypatch.setattr(endpoint.accounts, "list_accounts", AsyncMock(return_value=[mine]))

    listed = await endpoint.list_im_platforms(db=None, current_user=USER)

    weixin, wecom = listed
    assert weixin.platform is Platform.WEIXIN
    assert weixin.account is None
    assert wecom.platform is Platform.WECOM
    assert wecom.account.claimed
    assert wecom.account.channel_fault is ImChannelFault.UNAVAILABLE


async def test_no_response_carries_a_credential_or_a_platform_id(monkeypatch) -> None:
    monkeypatch.setattr(endpoint.accounts, "list_accounts", AsyncMock(return_value=[_account()]))

    listed = await endpoint.list_im_platforms(db=None, current_user=USER)

    payload = str([row.model_dump() for row in listed])
    assert "gAAAA-sealed" not in payload
    assert "bot-1" not in payload


async def test_a_qr_login_begins(monkeypatch) -> None:
    begin = AsyncMock(return_value=SimpleNamespace(login_id="L", qr_content="Q"))
    monkeypatch.setattr(endpoint.qr_logins, "begin_qr_login", begin)

    started = await endpoint.begin_im_qr_login.__wrapped__(
        request=None,
        body=ImQrLoginCreate(platform=Platform.WEIXIN),
        redis="redis",
        current_user=USER,
    )

    assert (started.login_id, started.qr_content) == ("L", "Q")
    begin.assert_awaited_once_with("redis", 7, Platform.WEIXIN)


class TestQrLoginStatus:
    async def _read(self, monkeypatch, outcome, db):
        monkeypatch.setattr(endpoint.qr_logins, "poll_qr_login", AsyncMock(return_value=outcome))
        return await endpoint.read_im_qr_login.__wrapped__(
            request=None, login_id="L", db=db, redis="redis", current_user=USER
        )

    @pytest.mark.parametrize(
        ("outcome", "status"),
        [
            (QrPending(scanned=False), "pending"),
            (QrPending(scanned=True), "scanned"),
            (QrExpired(), "expired"),
        ],
    )
    async def test_an_unfinished_login_commits_nothing(
        self, monkeypatch, order, outcome, status
    ) -> None:
        db, events = order

        answer = await self._read(monkeypatch, outcome, db)

        assert answer.status == status
        assert answer.connection is None
        assert events == []

    async def test_a_code_the_platform_replaced_reaches_the_page(self, monkeypatch, order) -> None:
        db, _events = order

        waiting = await self._read(monkeypatch, QrPending(scanned=False, qr_content="code-2"), db)
        standing = await self._read(monkeypatch, QrPending(scanned=False), db)

        assert waiting.qr_content == "code-2"
        # A platform whose first code stands says nothing: the page keeps it.
        assert standing.qr_content is None

    async def test_the_credential_a_connection_replaced_is_released_last(
        self, monkeypatch, order
    ) -> None:
        # After the commit: until then the old credential is still the row's.
        db, events = order
        connection = ImConnection(
            _account(owner_external_id="u-1"),
            claim_code=None,
            replaced=StaleCredential(Platform.WECOM, "old-sealed"),
        )

        await self._read(monkeypatch, connection, db)

        assert events == ["commit", "notify", "release old-sealed"]

    async def test_a_connected_login_is_committed_then_the_gateway_told(
        self, monkeypatch, order
    ) -> None:
        db, events = order
        connection = ImConnection(_account(owner_external_id="u-1"), claim_code=None)

        answer = await self._read(monkeypatch, connection, db)

        assert answer.status == "connected"
        assert answer.connection.account.claimed
        assert answer.connection.claim is None
        assert events == ["commit", "notify"]

    async def test_a_connection_that_does_not_commit_is_undone(self, monkeypatch, order) -> None:
        # Left in place, the attempt would answer "scanned" until it expired
        # and the platform would keep the scan for an account that is not.
        db, events = order
        db.commit.side_effect = RuntimeError("connection lost")
        undo = AsyncMock()
        monkeypatch.setattr(endpoint.qr_logins, "undo_connected", undo)
        connection = ImConnection(_account(owner_external_id="u-1"), claim_code=None)

        with pytest.raises(RuntimeError):
            await self._read(monkeypatch, connection, db)

        undo.assert_awaited_once_with("redis", "L")
        assert events == []

    async def test_an_account_without_an_owner_comes_with_its_claim_code(
        self, monkeypatch, order
    ) -> None:
        db, _events = order

        answer = await self._read(monkeypatch, ImConnection(_account(), claim_code="123456"), db)

        assert not answer.connection.account.claimed
        assert answer.connection.claim.claim_code == "123456"
        assert answer.connection.claim.expires_in == endpoint.accounts.CLAIM_CODE_TTL_SECONDS


async def test_a_claim_code_is_issued_for_the_callers_own_account(monkeypatch) -> None:
    get = AsyncMock(return_value=_account())
    monkeypatch.setattr(endpoint.accounts, "get_account", get)
    monkeypatch.setattr(endpoint.accounts, "issue_claim_code", AsyncMock(return_value="654321"))

    answer = await endpoint.issue_im_claim_code.__wrapped__(
        request=None, account_id=5, db="db", redis="redis", current_user=USER
    )

    get.assert_awaited_once_with("db", 7, 5)
    assert answer.claim_code == "654321"
    assert answer.expires_in == endpoint.accounts.CLAIM_CODE_TTL_SECONDS


async def test_a_qr_login_the_caller_walked_away_from_is_cancelled_as_theirs(monkeypatch) -> None:
    cancel = AsyncMock()
    monkeypatch.setattr(endpoint.qr_logins, "cancel_qr_login", cancel)

    await endpoint.cancel_im_qr_login(login_id="L", redis="redis", current_user=USER)

    cancel.assert_awaited_once_with("redis", 7, "L")


async def test_disconnecting_commits_tells_the_gateway_then_releases(monkeypatch, order) -> None:
    db, events = order
    account = _account()
    get = AsyncMock(return_value=account)
    disconnect = AsyncMock(return_value=StaleCredential(Platform.WECOM, "sealed"))
    monkeypatch.setattr(endpoint.accounts, "get_account", get)
    monkeypatch.setattr(endpoint.accounts, "disconnect_account", disconnect)

    await endpoint.disconnect_im_account(account_id=5, db=db, redis="redis", current_user=USER)

    # Looked up among the caller's own: someone else's is not found.
    get.assert_awaited_once_with(db, 7, 5)
    disconnect.assert_awaited_once_with(db, "redis", account)
    # The platform is let go of last, once the account is gone for good.
    assert events == ["commit", "notify", "release sealed"]


def test_a_session_row_says_which_chat_platform_it_came_from() -> None:
    # The sidebar lists a chat's sessions under its platform, not with the
    # tasks started on the page.
    now = datetime.now(UTC)
    row = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        user_id=7,
        title="周报",
        status="IDLE",
        tier="STANDARD",
        agent_type="FULL",
        project_id=None,
        expert_id=None,
        created_at=now,
        updated_at=now,
        pinned_at=None,
        im_platform=Platform.WEIXIN,
        mail_conversation=False,
        thinking_effort="high",
    )

    assert SessionResponse.model_validate(row).model_dump(mode="json")["im_platform"] == "WEIXIN"
