"""Connectors whose tools come from a Composio app
(``app.services.connector.composio`` and the endpoints over it).

Composio is faked: its accounts by a stand-in recording what was linked and
revoked, its tool listing by an HTTP transport answering with the shapes
its API returns. These pin the rules around it — which grant a return
finishes, what is refused, that no grant is left with no row naming it,
and that only read-only tools are ever offered.
"""

import json
from argparse import Namespace
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.api.public import mcp_server as endpoint
from app.errors import (
    ConnectorAppFixedError,
    ConnectorAppTakenError,
    ConnectorAppUnavailableError,
    ConnectorAuthorizationExpiredError,
    ConnectorAuthorizationIncompleteError,
    ConnectorAuthorizationSupersededError,
    ConnectorCatalogEntryNotFoundError,
    ConnectorCatalogSourceFixedError,
    ConnectorCatalogUrlTakenError,
    ConnectorNotAuthorizedError,
    ConnectorNotComposioError,
    ConnectorNotFoundError,
    ConnectorUrlConflictError,
    OAuthNotConfiguredError,
)
from app.integrations.composio.accounts import AccountLink, ConnectedAccount
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.composio.toolkits import AppTool, ComposioToolkits
from app.models.mcp_server import ONE_PER_APP, ONE_PER_URL, MCPServer, MCPServerAuthType
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.schemas.mcp_server import (
    MAX_DISABLED_TOOLS,
    ConnectorCreate,
    ConnectorResponse,
    ConnectorUpdate,
)
from app.services.composio import composio_user_id
from app.services.connector import catalog, composio
from app.services.localized_text import DEFAULT_LOCALE
from app.services.mail import deployment as mail_deployment
from scripts import manage_connector_catalog as script
from tests.compiled_sql import compiled_sql
from tests.redis_fakes import FakeRedis

USER_ID = 7
OWNER = composio_user_id(USER_ID)
RETURN_URL = "https://app/connectors/composio/callback"


class FakeAccounts:
    """Composio's connected accounts: each ``link`` hands out a new id;
    ``accounts`` is what reading one answers. Records what was revoked."""

    def __init__(self) -> None:
        self.accounts: dict[str, ConnectedAccount] = {}
        self.linked: list[tuple[str, str, str]] = []
        self.revoked: list[str] = []
        self.unreadable = False

    async def link(self, owner_id: str, auth_config_id: str, return_url: str) -> AccountLink:
        self.linked.append((owner_id, auth_config_id, return_url))
        return AccountLink(account_id=f"ca_{len(self.linked)}", authorization_url="https://consent")

    async def read(self, account_id: str) -> ConnectedAccount:
        if self.unreadable:
            raise ComposioUnavailableError("down")
        return self.accounts[account_id]

    async def revoke(self, account_id: str) -> None:
        self.revoked.append(account_id)


def _app_tool(slug: str, **overrides: object) -> AppTool:
    values: dict[str, object] = {
        "slug": slug,
        "description": "d",
        "read_only": True,
        "destructive": False,
        "deprecated": False,
        "important": False,
    }
    return AppTool(**(values | overrides))  # type: ignore[arg-type]


class FakeToolkits:
    """Composio's tool listing. ``meanwhile`` runs while it answers — what
    happens elsewhere while a finish waits on Composio."""

    def __init__(self) -> None:
        self.listed = [_app_tool("SLACK_LIST_CHANNELS", description="List.")]
        self.down = False
        self.meanwhile: Callable[[], Awaitable[object]] | None = None

    async def tools(self, toolkit: str, *, read_only: bool = False) -> list[AppTool]:
        assert read_only
        if self.meanwhile is not None:
            await self.meanwhile()
        if self.down:
            raise ComposioUnavailableError("down")
        return self.listed


@pytest.fixture
def accounts(monkeypatch) -> FakeAccounts:
    fake = FakeAccounts()
    monkeypatch.setattr(composio, "composio_accounts", lambda: fake)
    monkeypatch.setattr(composio.settings, "composio_api_key", "ak_test")
    monkeypatch.setattr(composio.settings, "connector_authorization_return_url", RETURN_URL)
    monkeypatch.setattr(composio, "release_connection", AsyncMock())
    return fake


@pytest.fixture
def toolkits(monkeypatch, accounts) -> FakeToolkits:
    fake = FakeToolkits()
    monkeypatch.setattr(composio, "composio_toolkits", lambda: fake)
    return fake


def _connector(**overrides: object) -> MCPServer:
    values: dict[str, object] = {
        "id": 11,
        "user_id": USER_ID,
        "name": "Slack",
        "composio_toolkit": "slack",
        "auth_type": MCPServerAuthType.COMPOSIO,
        "connected": False,
        "tool_count": 0,
        "oauth_reauthorization_required": False,
        "last_connect_failed": False,
    }
    return MCPServer(**(values | overrides))


def _account(**overrides: object) -> ConnectedAccount:
    values: dict[str, object] = {
        "owner_id": OWNER,
        "auth_config_id": "ac_slack",
        "active": True,
        "data": {},
    }
    return ConnectedAccount(**(values | overrides))  # type: ignore[arg-type]


def _db(auth_config_id: str | None = "ac_slack", row: MCPServer | None = None) -> MagicMock:
    """The session: ``scalar`` answers the auth config lookup, ``get`` the
    locked re-read of the Connector."""
    return MagicMock(
        scalar=AsyncMock(return_value=auth_config_id),
        get=AsyncMock(return_value=row),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )


async def _begun(redis: FakeRedis, connector: MCPServer | None = None) -> None:
    await composio.begin_authorization(_db(), redis, connector or _connector())


async def _finish(
    redis: FakeRedis, row: MCPServer | None, *, connector: MCPServer | None = None
) -> tuple[MCPServer, list[tuple]]:
    """Finish ``connector`` (by default ``row``) with ``row`` as what the
    locked re-read finds; returns it and the revocations deferred."""
    deferred: list[tuple] = []
    finished = await composio.finish_authorization(
        _db(row=row),
        redis,
        connector or row or _connector(),
        defer=lambda *call: deferred.append(call),
    )
    return finished, deferred


class TestBeginning:
    async def test_links_through_the_apps_config_under_the_users_name(self, toolkits, accounts):
        redis = FakeRedis()

        url = await composio.begin_authorization(_db(), redis, _connector())

        assert url == "https://consent"
        assert accounts.linked == [(OWNER, "ac_slack", f"{RETURN_URL}?connector=11")]
        assert set(redis.values.values()) == {"ca_1"}

    async def test_the_user_is_the_one_their_mailboxes_are_under(self):
        # One person is one Composio user, whichever feature granted what.
        assert OWNER == mail_deployment.authorizer_user_id(USER_ID) == "hkgai-office:7"

    async def test_a_second_attempt_revokes_the_first(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)

        assert set(redis.values.values()) == {"ca_2"}
        assert accounts.revoked == ["ca_1"]

    async def test_an_app_no_entry_offers_any_more_is_refused(self, toolkits, accounts):
        with pytest.raises(ConnectorCatalogEntryNotFoundError):
            await composio.begin_authorization(_db(None), FakeRedis(), _connector())

        assert accounts.linked == []

    async def test_composio_failing_reads_as_the_app_unavailable(
        self, toolkits, accounts, monkeypatch
    ):
        async def down(*_args):
            raise ComposioUnavailableError("down")

        monkeypatch.setattr(accounts, "link", down)

        with pytest.raises(ConnectorAppUnavailableError):
            await _begun(FakeRedis())

    @pytest.mark.parametrize("setting", ["composio_api_key", "connector_authorization_return_url"])
    async def test_nothing_is_begun_where_apps_are_not_set_up(
        self, toolkits, accounts, monkeypatch, setting
    ):
        monkeypatch.setattr(composio.settings, setting, "")

        with pytest.raises(OAuthNotConfiguredError):
            await _begun(FakeRedis())


class TestFinishing:
    async def test_the_grant_the_connector_started_is_recorded_with_its_tools(
        self, toolkits, accounts
    ):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        row = _connector(oauth_reauthorization_required=True, last_connect_failed=True)

        connector, deferred = await _finish(redis, row)

        assert connector is row
        assert connector.composio_account_id == "ca_1"
        assert connector.connected
        assert not connector.oauth_reauthorization_required
        assert not connector.last_connect_failed
        assert connector.tools_preview == [{"name": "SLACK_LIST_CHANNELS", "description": "List."}]
        assert connector.tool_count == 1
        assert deferred == []
        assert accounts.revoked == []

    async def test_a_reauthorization_revokes_the_grant_it_replaced_after_the_commit(
        self, toolkits, accounts
    ):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()

        connector, deferred = await _finish(
            redis, _connector(composio_account_id="ca_old", connected=True)
        )

        assert connector.composio_account_id == "ca_1"
        assert deferred == [(composio.revoke, "ca_old")]
        assert accounts.revoked == []

    async def test_the_grant_replaced_is_the_one_the_locked_row_holds(self, toolkits, accounts):
        # Read under the lock, not off the copy from before Composio
        # answered: a grant recorded meanwhile is the one this replaces.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        db = _db(row=_connector(composio_account_id="ca_meanwhile"))
        deferred: list[tuple] = []

        await composio.finish_authorization(
            db, redis, _connector(), defer=lambda *call: deferred.append(call)
        )

        assert deferred == [(composio.revoke, "ca_meanwhile")]
        assert db.get.await_args.kwargs == {"with_for_update": True, "populate_existing": True}

    async def test_a_replayed_return_finds_nothing_to_finish(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        await _finish(redis, _connector())

        with pytest.raises(ConnectorAuthorizationExpiredError):
            await _finish(redis, _connector())

    async def test_only_the_latest_attempt_finishes(self, toolkits, accounts):
        # The superseded one was revoked when the second began; finishing
        # takes the one the user started last, whichever tab returns.
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)
        accounts.accounts["ca_2"] = _account()

        connector, _ = await _finish(redis, _connector())

        assert connector.composio_account_id == "ca_2"
        assert accounts.revoked == ["ca_1"]

    async def test_a_disconnect_while_at_composio_lands_nothing(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        row = _connector()
        toolkits.meanwhile = lambda: composio.release(redis, row, defer=lambda *_call: None)

        with pytest.raises(ConnectorAuthorizationExpiredError):
            await _finish(redis, row)

        assert row.composio_account_id is None and not row.connected
        assert accounts.revoked == ["ca_1"]

    async def test_a_newer_attempt_while_at_composio_wins(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        row = _connector()
        toolkits.meanwhile = lambda: _begun(redis)

        with pytest.raises(ConnectorAuthorizationSupersededError):
            await _finish(redis, row)

        assert row.composio_account_id is None
        assert accounts.revoked == ["ca_1"]
        assert redis.values[composio._pending_key(row.id)] == "ca_2"

    async def test_a_grant_finished_for_a_deleted_connector_is_revoked(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()

        with pytest.raises(ConnectorNotFoundError):
            await _finish(redis, None, connector=_connector())

        assert accounts.revoked == ["ca_1"]

    async def test_a_declined_grant_is_refused_and_revoked(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account(active=False)

        with pytest.raises(ConnectorAuthorizationIncompleteError):
            await _finish(redis, _connector())

        assert accounts.revoked == ["ca_1"]

    async def test_a_grant_under_someone_else_is_refused_and_left_alone(self, toolkits, accounts):
        # The id came from this Connector's own begin, so this is Composio
        # misbehaving — and the grant is not ours to revoke.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account(owner_id=composio_user_id(USER_ID + 1))

        with pytest.raises(ConnectorAppUnavailableError):
            await _finish(redis, _connector())

        assert accounts.revoked == []

    async def test_an_unreadable_grant_is_revoked(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.unreadable = True

        with pytest.raises(ConnectorAppUnavailableError):
            await _finish(redis, _connector())

        assert accounts.revoked == ["ca_1"]

    async def test_a_grant_whose_tools_cannot_be_listed_is_not_kept(self, toolkits, accounts):
        # Without the list the worker would expose nothing.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        toolkits.down = True

        with pytest.raises(ConnectorAppUnavailableError):
            await _finish(redis, _connector())

        assert accounts.revoked == ["ca_1"]


class TestReleasing:
    async def test_the_grant_and_any_pending_one_are_revoked_after_the_change(
        self, toolkits, accounts
    ):
        redis = FakeRedis()
        await _begun(redis)
        connector = _connector(composio_account_id="ca_held", connected=True)
        deferred: list[tuple] = []

        await composio.release(redis, connector, defer=lambda *call: deferred.append(call))

        assert connector.composio_account_id is None
        assert sorted(args[1] for args in deferred) == ["ca_1", "ca_held"]
        assert all(args[0] is composio.revoke for args in deferred)
        assert accounts.revoked == []  # not before the change commits
        assert redis.values == {}

    async def test_a_remote_server_is_none_of_its_business(self, accounts):
        deferred: list[tuple] = []
        connector = _connector(composio_toolkit=None, url="https://mcp.example.com/mcp")

        await composio.release(FakeRedis(), connector, defer=lambda *call: deferred.append(call))

        assert deferred == []

    async def test_revoking_is_best_effort(self, accounts, monkeypatch):
        async def down(_account_id):
            raise ComposioUnavailableError("down")

        monkeypatch.setattr(accounts, "revoke", down)

        await composio.revoke("ca_1")  # logged, not raised


class TestTheEndpoints:
    """The parts of the HTTP surface that are Composio's own: deleting,
    disconnecting, finishing for a row that is gone."""

    @pytest.fixture
    def owned(self, monkeypatch):
        connector = _with_timestamps(_connector(composio_account_id="ca_held", connected=True))
        monkeypatch.setattr(endpoint, "_get_owned_connector", AsyncMock(return_value=connector))
        monkeypatch.setattr(endpoint.authorization, "release", AsyncMock())
        return connector

    async def test_deleting_revokes_the_grant(self, accounts, owned):
        tasks = BackgroundTasks()
        db = MagicMock(delete=AsyncMock(), commit=AsyncMock())

        await endpoint.delete_connector(owned.id, tasks, db, FakeRedis(), MagicMock(id=USER_ID))
        await tasks()

        db.delete.assert_awaited_once_with(owned)
        assert accounts.revoked == ["ca_held"]

    async def test_disconnecting_gives_the_grant_up(self, accounts, owned):
        tasks = BackgroundTasks()
        db = MagicMock(commit=AsyncMock(), refresh=AsyncMock())

        await endpoint.update_connector.__wrapped__(
            MagicMock(),
            owned.id,
            ConnectorUpdate(connected=False),
            tasks,
            db,
            FakeRedis(),
            MagicMock(id=USER_ID),
        )
        await tasks()

        assert not owned.connected and owned.composio_account_id is None
        assert accounts.revoked == ["ca_held"]

    async def test_connecting_without_a_grant_is_refused(self, accounts, owned):
        owned.composio_account_id = None
        with pytest.raises(ConnectorNotAuthorizedError):
            endpoint._reject_connecting_without_a_grant(owned)

    @pytest.mark.parametrize(
        "body",
        [
            ConnectorUpdate(url="https://mcp.example.com/mcp"),
            ConnectorUpdate(auth_type=MCPServerAuthType.NONE),
            # Composio offers an app tools only; the worker would read
            # resources from no one.
            ConnectorUpdate(resources_enabled=True),
        ],
    )
    def test_an_apps_source_auth_and_resources_cannot_be_edited(self, body):
        with pytest.raises(ConnectorAppFixedError):
            endpoint._reject_unprovisionable(_connector(), body, url_changed=body.url is not None)

    def test_switching_an_apps_resources_off_is_no_edit(self):
        endpoint._reject_unprovisionable(
            _connector(), ConnectorUpdate(resources_enabled=False), url_changed=False
        )

    async def test_finishing_connects_the_app_and_revokes_the_old_grant_after(
        self, toolkits, accounts, owned
    ):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        tasks = BackgroundTasks()

        response = await endpoint.create_connector_composio_authorization.__wrapped__(
            MagicMock(), owned.id, tasks, _db(row=owned), redis, MagicMock(id=USER_ID)
        )
        assert accounts.revoked == []
        await tasks()

        assert response.authorized and response.connected
        assert accounts.revoked == ["ca_held"]

    async def test_finishing_is_only_for_an_app(self, accounts, owned):
        owned.auth_type, owned.composio_toolkit = MCPServerAuthType.OAUTH, None
        owned.url = "https://mcp.example.com/mcp"

        with pytest.raises(ConnectorNotComposioError):
            await endpoint.create_connector_composio_authorization.__wrapped__(
                MagicMock(), owned.id, BackgroundTasks(), _db(), FakeRedis(), MagicMock(id=USER_ID)
            )

    async def test_relisting_an_apps_tools_asks_composio_not_a_server(
        self, toolkits, accounts, owned, monkeypatch
    ):
        monkeypatch.setattr(endpoint, "release_connection", AsyncMock())
        monkeypatch.setattr(endpoint, "probe", AsyncMock(side_effect=AssertionError("probed")))
        toolkits.listed = [_app_tool("SLACK_A"), _app_tool("SLACK_B")]

        response = await endpoint.create_connector_tool_listing.__wrapped__(
            MagicMock(), owned.id, _db(), MagicMock(id=USER_ID)
        )

        assert [tool["name"] for tool in owned.tools_preview] == ["SLACK_A", "SLACK_B"]
        assert response.tool_count == 2

    async def test_relisting_when_composio_fails_reads_as_the_app_unavailable(
        self, toolkits, accounts, owned, monkeypatch
    ):
        monkeypatch.setattr(endpoint, "release_connection", AsyncMock())
        toolkits.down = True

        with pytest.raises(ConnectorAppUnavailableError):
            await endpoint.create_connector_tool_listing.__wrapped__(
                MagicMock(), owned.id, _db(), MagicMock(id=USER_ID)
            )

    def test_authorized_means_holding_a_grant(self):
        assert not endpoint._to_response(_with_timestamps(_connector())).authorized
        assert endpoint._to_response(
            _with_timestamps(_connector(composio_account_id="ca_1"))
        ).authorized


class TestAdding:
    """``POST /connectors`` with an app's catalog entry: nothing to probe,
    and one per app per user."""

    @pytest.fixture
    def entry(self, monkeypatch) -> MCPServerCatalogEntry:
        entry = MCPServerCatalogEntry(
            id=3,
            name="Slack",
            composio_toolkit="slack",
            composio_auth_config_id="ac_slack",
            auth_type=MCPServerAuthType.COMPOSIO,
        )
        monkeypatch.setattr(catalog, "get_published_entry", AsyncMock(return_value=entry))
        monkeypatch.setattr(endpoint, "probe", AsyncMock(side_effect=AssertionError("probed")))
        return entry

    def _db(self, *, taken: bool = False) -> MagicMock:
        async def refresh(connector: MCPServer) -> None:
            # What the insert's server defaults fill in.
            connector.id = 11
            connector.oauth_reauthorization_required = connector.last_connect_failed = False
            _with_timestamps(connector)

        found = MagicMock(first=MagicMock(return_value=(1,) if taken else None))
        return MagicMock(
            execute=AsyncMock(return_value=found),
            commit=AsyncMock(),
            refresh=AsyncMock(side_effect=refresh),
        )

    async def _add(self, db: MagicMock) -> ConnectorResponse:
        return await endpoint.create_connector.__wrapped__(
            MagicMock(), ConnectorCreate(catalog_id=3), db, MagicMock(id=USER_ID), DEFAULT_LOCALE
        )

    async def test_an_app_is_stored_disconnected_and_unprobed(self, entry):
        db = self._db()

        response = await self._add(db)

        connector = db.add.call_args.args[0]
        assert (connector.url, connector.composio_toolkit) == (None, "slack")
        assert not response.connected and not response.authorized
        db.commit.assert_awaited_once()

    async def test_an_app_the_user_already_has_is_refused(self, entry):
        db = self._db(taken=True)

        with pytest.raises(ConnectorAppTakenError):
            await self._add(db)

        db.add.assert_not_called()


def _refusal(constraint: str) -> IntegrityError:
    """What the driver raises when ``constraint`` refuses a write."""
    orig = Exception("constraint violated")
    orig.diag = SimpleNamespace(constraint_name=constraint)  # type: ignore[attr-defined]
    return IntegrityError("INSERT", {}, orig)


class TestALostRace:
    """A concurrent add that got there first is refused by the constraint,
    and read as the conflict it names."""

    async def _committed(self, constraint: str) -> None:
        db = MagicMock(commit=AsyncMock(side_effect=_refusal(constraint)), rollback=AsyncMock())
        await endpoint._commit_or_conflict(db, _connector())

    async def test_for_the_app(self):
        with pytest.raises(ConnectorAppTakenError):
            await self._committed(ONE_PER_APP)

    async def test_for_the_server(self):
        with pytest.raises(ConnectorUrlConflictError):
            await self._committed(ONE_PER_URL)

    async def test_any_other_refusal_is_not_a_conflict(self):
        with pytest.raises(IntegrityError):
            await self._committed("mcp_server_user_id_fkey")


def _with_timestamps(connector: MCPServer) -> MCPServer:
    """What a row read back from the database carries, for the response."""
    connector.created_at = connector.updated_at = datetime.now(UTC)
    connector.disabled_tools = []
    connector.advertised_icons = []
    connector.resources_enabled = False
    return connector


def _tool(slug: str, *tags: str, deprecated: bool = False, description: str = "d") -> dict:
    return {
        "slug": slug,
        "description": description,
        "tags": list(tags),
        "is_deprecated": deprecated,
    }


class TestTheListing:
    """Composio's tool listing, read as it describes each tool."""

    async def _listed(
        self, *pages: dict, read_only: bool = True
    ) -> tuple[list[AppTool], list[httpx.Request]]:
        requests: list[httpx.Request] = []
        answers = iter(pages)

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=next(answers))

        toolkits = ComposioToolkits("ak_test", transport=httpx.MockTransport(answer))
        return await toolkits.tools("slack", read_only=read_only), requests

    async def test_each_tool_carries_what_composio_says_of_it(self):
        tools, requests = await self._listed(
            {
                "items": [
                    _tool("SLACK_LIST_CHANNELS", "readOnlyHint", "important"),
                    _tool("SLACK_DELETE_FILE", "readOnlyHint", "destructiveHint"),
                    _tool("SLACK_OLD_SEARCH", "readOnlyHint", deprecated=True),
                    {"slug": "", "tags": ["readOnlyHint"]},
                ],
                "next_cursor": None,
            }
        )

        assert tools == [
            _app_tool("SLACK_LIST_CHANNELS", important=True),
            _app_tool("SLACK_DELETE_FILE", destructive=True),
            _app_tool("SLACK_OLD_SEARCH", deprecated=True),
        ]
        params = requests[0].url.params
        assert (params["toolkit_slug"], params["tags"]) == ("slack", "readOnlyHint")
        assert requests[0].headers["x-api-key"] == "ak_test"

    async def test_unnarrowed_it_asks_for_every_tool(self):
        _, requests = await self._listed({"items": [], "next_cursor": None}, read_only=False)

        assert "tags" not in requests[0].url.params

    async def test_every_page_is_read(self):
        tools, requests = await self._listed(
            {"items": [_tool("A", "readOnlyHint")], "next_cursor": "c2"},
            {"items": [_tool("B", "readOnlyHint")], "next_cursor": None},
        )

        assert [tool.slug for tool in tools] == ["A", "B"]
        assert requests[1].url.params["cursor"] == "c2"

    async def test_a_listing_that_never_ends_is_composio_unavailable(self):
        toolkits = ComposioToolkits(
            "ak_test",
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(200, json={"items": [], "next_cursor": "again"})
            ),
        )

        with pytest.raises(ComposioUnavailableError):
            await toolkits.tools("slack", read_only=True)

    async def test_a_failed_listing_is_composio_unavailable(self):
        toolkits = ComposioToolkits(
            "ak_test", transport=httpx.MockTransport(lambda _request: httpx.Response(503))
        )

        with pytest.raises(ComposioUnavailableError):
            await toolkits.tools("slack", read_only=True)


class TestWhatAnAppOffers:
    """Of the tools listed, which an agent is offered (``_offered_tools``):
    every schema is in the model's context on every step."""

    def test_only_tools_that_only_read_are_offered(self):
        offered = composio._offered_tools(
            [
                _app_tool("READS"),
                _app_tool("WRITES", read_only=False),
                _app_tool("DESTROYS", destructive=True),
                _app_tool("OLD", deprecated=True),
            ]
        )

        assert [item["name"] for item in offered] == ["READS"]

    def test_an_app_that_fits_offers_every_tool_in_composios_order(self):
        tools = [_app_tool(f"T{n}", description="x" * 900, important=n == 5) for n in range(40)]

        offered = composio._offered_tools(tools)

        assert [item["name"] for item in offered] == ["T5"] + [f"T{n}" for n in range(40) if n != 5]
        assert set(offered[0]) == {"name", "description"}
        assert len(offered[0]["description"]) == 500

    def test_a_large_app_offers_its_important_tools_first_then_fills_the_cap(self):
        tools = [_app_tool(f"T{n}", important=n % 10 == 0) for n in range(300)]

        offered = [item["name"] for item in composio._offered_tools(tools)]

        important = [f"T{n}" for n in range(0, 300, 10)]
        rest = [f"T{n}" for n in range(300) if n % 10]
        assert offered == important + rest[: composio._MAX_APP_TOOLS - len(important)]

    def test_a_large_app_with_nothing_marked_important_still_offers_the_cap(self):
        tools = [_app_tool(f"T{n}") for n in range(100)]

        offered = composio._offered_tools(tools)

        assert [item["name"] for item in offered] == [f"T{n}" for n in range(64)]

    def test_every_offered_tool_can_be_switched_off(self):
        # ``disabled_tools`` holds at most MAX_DISABLED_TOOLS names.
        assert composio._MAX_APP_TOOLS <= MAX_DISABLED_TOOLS


class TestTheCatalog:
    def _entry(self, **overrides: object) -> MCPServerCatalogEntry:
        values: dict[str, object] = {
            "id": 3,
            "name": "Slack",
            "composio_toolkit": "slack",
            "composio_auth_config_id": "ac_slack",
            "auth_type": MCPServerAuthType.COMPOSIO,
        }
        return MCPServerCatalogEntry(**(values | overrides))

    def test_an_app_becomes_a_disconnected_connector_without_a_url(self):
        connector = catalog.build_connector(self._entry(), user_id=USER_ID, locale=DEFAULT_LOCALE)

        assert (connector.url, connector.composio_toolkit) == (None, "slack")
        assert connector.auth_type == MCPServerAuthType.COMPOSIO
        assert not connector.connected
        assert connector.composio_account_id is None

    async def _listing_sql(self) -> str:
        db = AsyncMock()
        db.execute.return_value = MagicMock(scalars=MagicMock(return_value=iter(())))
        await catalog.list_published(db)
        return compiled_sql(db.execute.await_args.args[0])

    async def test_apps_are_hidden_where_they_are_not_set_up(self, monkeypatch):
        monkeypatch.setattr(composio.settings, "composio_api_key", "ak_test")
        monkeypatch.setattr(composio.settings, "connector_authorization_return_url", "")

        assert "composio_toolkit IS NULL" in await self._listing_sql()

    async def test_apps_are_offered_once_set_up(self, monkeypatch):
        monkeypatch.setattr(composio.settings, "composio_api_key", "ak_test")
        monkeypatch.setattr(composio.settings, "connector_authorization_return_url", RETURN_URL)

        assert "composio_toolkit IS NULL" not in await self._listing_sql()

    async def test_an_apps_entry_keeps_no_url_and_no_other_auth(self):
        for fields in ({"url": "https://mcp.example.com/mcp"}, {"auth_type": "OAUTH"}):
            with pytest.raises(ConnectorCatalogSourceFixedError):
                await catalog.update_entry(MagicMock(), self._entry(), fields)

    async def test_an_app_is_offered_once(self):
        db = MagicMock(scalar=AsyncMock(return_value=1))

        with pytest.raises(ConnectorCatalogUrlTakenError):
            await catalog.create_composio_entry(
                db, name="Slack", toolkit="slack", auth_config_id="ac_slack"
            )

    def test_the_client_can_tell_an_app_from_a_server(self):
        assert "composio_toolkit" in ConnectorResponse.model_fields


class TestWhatTheClientMayAsk:
    @pytest.mark.parametrize(
        "make",
        [
            lambda: ConnectorCreate(
                name="x", url="https://mcp.example.com/mcp", auth_type=MCPServerAuthType.COMPOSIO
            ),
            lambda: ConnectorUpdate(auth_type=MCPServerAuthType.COMPOSIO),
        ],
    )
    def test_composio_comes_only_from_the_catalog(self, make):
        with pytest.raises(ValidationError):
            make()


class TestTheConstraints:
    """What the database refuses, read off the model it is migrated from."""

    def _checks(self, model: type) -> dict[str, str]:
        return {
            constraint.name: str(constraint.sqltext)
            for constraint in model.__table__.constraints
            if constraint.name and constraint.name.startswith("ck_")
        }

    def test_a_connector_has_exactly_one_source(self):
        check = self._checks(MCPServer)["ck_mcp_server_one_source"]

        assert "(url IS NULL) <> (composio_toolkit IS NULL)" in check
        assert "(composio_toolkit IS NULL) = (auth_type <> 'COMPOSIO')" in check
        assert MCPServer.__table__.c.url.nullable

    def test_one_connector_per_app_per_user(self):
        uniques = {
            constraint.name: [column.name for column in constraint.columns]
            for constraint in MCPServer.__table__.constraints
            if constraint.name and constraint.name.startswith("uq_")
        }

        assert uniques["uq_mcp_server_user_id_composio_toolkit"] == ["user_id", "composio_toolkit"]
        assert uniques["uq_mcp_server_user_id_url"] == ["user_id", "url"]

    def test_a_catalog_entry_is_a_whole_server_or_a_whole_app(self):
        checks = self._checks(MCPServerCatalogEntry)

        assert checks["ck_mcp_server_catalog_composio_complete"] == (
            "(composio_toolkit IS NULL) = (composio_auth_config_id IS NULL)"
        )
        # Worded as the user row's rule, so the two read as one.
        assert (
            checks["ck_mcp_server_catalog_one_source"]
            == (self._checks(MCPServer)["ck_mcp_server_one_source"])
        )

    def test_an_app_is_in_the_catalog_once(self):
        uniques = {
            constraint.name: [column.name for column in constraint.columns]
            for constraint in MCPServerCatalogEntry.__table__.constraints
            if constraint.name and constraint.name.startswith("uq_")
        }

        assert uniques["uq_mcp_server_catalog_composio_toolkit"] == ["composio_toolkit"]


class TestTheCatalogScript:
    """``add-composio``: Composio's calls faked, the database a stand-in."""

    @pytest.fixture
    def created(self, monkeypatch) -> list[tuple[str, str]]:
        """The auth configs created, as (toolkit, name)."""
        created: list[tuple[str, str]] = []

        async def create_auth_config(client, toolkit, name):
            created.append((toolkit, name))
            return "ac_new"

        toolkits = MagicMock(logo=AsyncMock(return_value="https://logos/slack.svg"))
        monkeypatch.setattr(script, "composio_client", lambda: object())
        monkeypatch.setattr(script, "composio_toolkits", lambda: toolkits)
        monkeypatch.setattr(script, "create_auth_config", create_auth_config)
        return created

    def _args(self, **overrides: object) -> Namespace:
        values: dict[str, object] = {
            "toolkit": "slack",
            "name": "Slack",
            "name_i18n": {"zh-CN": "Slack 工作区"},
            "description": None,
            "description_i18n": None,
            "sort_order": 5,
            "category": None,
        }
        return Namespace(**(values | overrides))

    async def test_creates_the_config_and_an_unpublished_entry(self, created):
        db = MagicMock(scalar=AsyncMock(return_value=None), flush=AsyncMock(), commit=AsyncMock())

        assert await script._add_composio(db, self._args()) == 0

        entry = db.add.call_args.args[0]
        assert (entry.composio_toolkit, entry.composio_auth_config_id) == ("slack", "ac_new")
        assert (entry.url, entry.auth_type) == (None, MCPServerAuthType.COMPOSIO)
        assert entry.icon_url == "https://logos/slack.svg"
        assert not entry.published
        assert entry.name_i18n == {"zh-CN": "Slack 工作区"}
        assert created == [("slack", "HKGAI Office slack")]
        db.commit.assert_awaited_once()

    async def test_an_app_already_offered_creates_no_config(self, created):
        db = MagicMock(scalar=AsyncMock(return_value=1), commit=AsyncMock())

        assert await script._add_composio(db, self._args()) == 1

        assert created == []
        db.commit.assert_not_awaited()

    def _addressed(self, entry: MCPServerCatalogEntry | None) -> MagicMock:
        """A database whose lookup by address finds ``entry``; a category
        lookup finds id 4."""
        found = MagicMock(scalar_one_or_none=MagicMock(return_value=entry))
        return MagicMock(
            execute=AsyncMock(return_value=found),
            scalar=AsyncMock(return_value=4),
            commit=AsyncMock(),
        )

    def _app_entry(self) -> MCPServerCatalogEntry:
        return MCPServerCatalogEntry(
            name="Slack", composio_toolkit="slack", published=False, category_id=None
        )

    async def test_publish_addresses_an_app_by_its_toolkit(self):
        entry = self._app_entry()
        db = self._addressed(entry)

        assert await script._set_published(db, Namespace(url=None, toolkit="slack"), True) == 0

        assert entry.published
        assert "composio_toolkit" in compiled_sql(db.execute.await_args.args[0])
        db.commit.assert_awaited_once()

    async def test_set_category_addresses_an_app_by_its_toolkit(self):
        entry = self._app_entry()
        db = self._addressed(entry)
        args = Namespace(url=None, toolkit="slack", category="Productivity", clear=False)

        assert await script._set_category(db, args) == 0

        assert entry.category_id == 4

    async def test_an_app_the_catalog_lacks_is_reported(self):
        db = self._addressed(None)

        assert await script._set_published(db, Namespace(url=None, toolkit="nope"), True) == 1

        db.commit.assert_not_awaited()


def test_the_preview_round_trips_as_json():
    # ``tools_preview`` is JSONB; the worker reads ``name`` from each item.
    preview = composio._offered_tools(
        [_app_tool("GITHUB_GET_A_PULL_REQUEST", description="Get a PR.")]
    )

    assert json.loads(json.dumps(preview)) == [
        {"name": "GITHUB_GET_A_PULL_REQUEST", "description": "Get a PR."}
    ]
