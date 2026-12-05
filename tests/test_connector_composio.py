"""Connectors whose tools come from a Composio app
(``app.services.connector.composio`` and the endpoints over it).

Composio is faked: its accounts by a stand-in recording what was linked and
revoked, its tool listing by an HTTP transport answering with the shapes
its API returns. These pin the rules around it — which grant a return
finishes, what is refused, that no grant is left with no row naming it,
and that only read-only tools are ever listed.
"""

import json
from argparse import Namespace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import BackgroundTasks
from pydantic import ValidationError

from app.api.public import mcp_server as endpoint
from app.errors import (
    ConnectorAuthorizationExpiredError,
    ConnectorAuthorizationIncompleteError,
    ConnectorCatalogEntryNotFoundError,
    ConnectorCatalogSourceFixedError,
    ConnectorCatalogUrlTakenError,
    ConnectorNotAuthorizedError,
    ConnectorNotFoundError,
    ConnectorOAuthChangeUnsupportedError,
    ConnectorUnreachableError,
    OAuthNotConfiguredError,
)
from app.integrations.composio.accounts import AccountLink, ConnectedAccount
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.composio.tools import AppTool, ComposioToolkits
from app.models.mcp_server import MCPServer, MCPServerAuthType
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
from app.services.mail import accounts as mail_accounts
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


class FakeToolkits:
    def __init__(self, tools: list[AppTool] | None = None) -> None:
        self.tools = tools if tools is not None else [AppTool("SLACK_LIST_CHANNELS", "List.", True)]
        self.down = False

    async def read_only_tools(self, toolkit: str) -> list[AppTool]:
        if self.down:
            raise ComposioUnavailableError("down")
        return self.tools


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


def _db(auth_config_id: str | None = "ac_slack") -> MagicMock:
    return MagicMock(scalar=AsyncMock(return_value=auth_config_id))


async def _begun(redis: FakeRedis, connector: MCPServer | None = None) -> None:
    await composio.begin_authorization(_db(), redis, connector or _connector())


class TestBeginning:
    async def test_links_through_the_apps_config_under_the_users_name(self, toolkits, accounts):
        redis = FakeRedis()

        url = await composio.begin_authorization(_db(), redis, _connector())

        assert url == "https://consent"
        assert accounts.linked == [(OWNER, "ac_slack", f"{RETURN_URL}?connector=11")]
        assert list(redis.values.values()) == ["ca_1"]

    async def test_the_user_is_the_one_their_mailboxes_are_under(self):
        # One person is one Composio user, whichever feature granted what.
        assert OWNER == mail_accounts.authorizer_user_id(USER_ID) == "hkgai-office:7"

    async def test_a_second_attempt_revokes_the_first(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)

        assert list(redis.values.values()) == ["ca_2"]
        assert accounts.revoked == ["ca_1"]

    async def test_an_app_no_entry_offers_any_more_is_refused(self, toolkits, accounts):
        with pytest.raises(ConnectorCatalogEntryNotFoundError):
            await composio.begin_authorization(_db(None), FakeRedis(), _connector())

        assert accounts.linked == []

    async def test_composio_unreachable_reads_as_unreachable(self, toolkits, accounts, monkeypatch):
        async def down(*_args):
            raise ComposioUnavailableError("down")

        monkeypatch.setattr(accounts, "link", down)

        with pytest.raises(ConnectorUnreachableError):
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
        connector = _connector(oauth_reauthorization_required=True, last_connect_failed=True)

        grant = await composio.finish_authorization(_db(), redis, connector)
        replaced = composio.record_grant(connector, grant)

        assert replaced is None
        assert connector.composio_account_id == "ca_1"
        assert connector.connected
        assert not connector.oauth_reauthorization_required
        assert not connector.last_connect_failed
        assert connector.tools_preview == [{"name": "SLACK_LIST_CHANNELS", "description": "List."}]
        assert connector.tool_count == 1
        assert accounts.revoked == []

    async def test_a_reauthorization_hands_back_the_grant_it_replaced(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        connector = _connector(composio_account_id="ca_old", connected=True)

        replaced = composio.record_grant(
            connector, await composio.finish_authorization(_db(), redis, connector)
        )

        assert replaced == "ca_old"
        assert connector.composio_account_id == "ca_1"

    async def test_a_replayed_return_finds_nothing_to_finish(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        await composio.finish_authorization(_db(), redis, _connector())

        with pytest.raises(ConnectorAuthorizationExpiredError):
            await composio.finish_authorization(_db(), redis, _connector())

    async def test_only_the_latest_attempt_finishes(self, toolkits, accounts):
        # The superseded one was revoked when the second began; finishing
        # takes the one the user started last, whichever tab returns.
        redis = FakeRedis()
        await _begun(redis)
        await _begun(redis)
        accounts.accounts["ca_2"] = _account()

        grant = await composio.finish_authorization(_db(), redis, _connector())

        assert grant.account_id == "ca_2"
        assert accounts.revoked == ["ca_1"]

    async def test_a_declined_grant_is_refused_and_revoked(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account(active=False)

        with pytest.raises(ConnectorAuthorizationIncompleteError):
            await composio.finish_authorization(_db(), redis, _connector())

        assert accounts.revoked == ["ca_1"]

    async def test_a_grant_under_someone_else_is_refused_and_left_alone(self, toolkits, accounts):
        # The id came from this Connector's own begin, so this is Composio
        # misbehaving — and the grant is not ours to revoke.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account(owner_id=composio_user_id(USER_ID + 1))

        with pytest.raises(ConnectorUnreachableError):
            await composio.finish_authorization(_db(), redis, _connector())

        assert accounts.revoked == []

    async def test_an_unreadable_grant_is_revoked(self, toolkits, accounts):
        redis = FakeRedis()
        await _begun(redis)
        accounts.unreadable = True

        with pytest.raises(ConnectorUnreachableError):
            await composio.finish_authorization(_db(), redis, _connector())

        assert accounts.revoked == ["ca_1"]

    async def test_a_grant_whose_tools_cannot_be_listed_is_not_kept(self, toolkits, accounts):
        # Without the list the worker would expose nothing.
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        toolkits.down = True

        with pytest.raises(ConnectorUnreachableError):
            await composio.finish_authorization(_db(), redis, _connector())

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
        ],
    )
    def test_an_apps_source_and_auth_cannot_be_edited(self, body):
        with pytest.raises(ConnectorOAuthChangeUnsupportedError):
            endpoint._reject_unprovisionable(_connector(), body, url_changed=body.url is not None)

    async def test_a_grant_finished_for_a_deleted_connector_is_revoked(
        self, toolkits, accounts, monkeypatch
    ):
        redis = FakeRedis()
        await _begun(redis)
        accounts.accounts["ca_1"] = _account()
        monkeypatch.setattr(
            endpoint,
            "_get_owned_connector",
            AsyncMock(side_effect=[_connector(), ConnectorNotFoundError("gone")]),
        )
        tasks = BackgroundTasks()

        with pytest.raises(ConnectorNotFoundError):
            await endpoint.create_connector_composio_authorization.__wrapped__(
                MagicMock(), 11, tasks, _db(), redis, MagicMock(id=USER_ID)
            )
        await tasks()

        assert accounts.revoked == ["ca_1"]

    def test_authorized_means_holding_a_grant(self):
        assert not endpoint._to_response(_with_timestamps(_connector())).authorized
        assert endpoint._to_response(
            _with_timestamps(_connector(composio_account_id="ca_1"))
        ).authorized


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


class TestReadOnlyListing:
    """Composio is asked for read-only tools, and its answer is checked
    again: a tool is kept only tagged read-only and not destructive."""

    async def _listed(self, *pages: dict) -> tuple[list[AppTool], list[httpx.Request]]:
        requests: list[httpx.Request] = []
        answers = iter(pages)

        def answer(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json=next(answers))

        toolkits = ComposioToolkits("ak_test", transport=httpx.MockTransport(answer))
        return await toolkits.read_only_tools("slack"), requests

    async def test_only_read_only_tools_are_kept(self):
        tools, requests = await self._listed(
            {
                "items": [
                    _tool("SLACK_LIST_CHANNELS", "readOnlyHint", "important"),
                    _tool("SLACK_SEND_MESSAGE"),
                    _tool("SLACK_DELETE_FILE", "readOnlyHint", "destructiveHint"),
                    _tool("SLACK_OLD_SEARCH", "readOnlyHint", deprecated=True),
                    _tool("SLACK_FIND_USERS", "readOnlyHint"),
                ],
                "next_cursor": None,
            }
        )

        assert tools == [
            AppTool("SLACK_LIST_CHANNELS", "d", important=True),
            AppTool("SLACK_FIND_USERS", "d", important=False),
        ]
        params = requests[0].url.params
        assert (params["toolkit_slug"], params["tags"]) == ("slack", "readOnlyHint")
        assert requests[0].headers["x-api-key"] == "ak_test"

    async def test_every_page_is_read(self):
        tools, requests = await self._listed(
            {"items": [_tool("A", "readOnlyHint")], "next_cursor": "c2"},
            {"items": [_tool("B", "readOnlyHint")], "next_cursor": None},
        )

        assert [tool.slug for tool in tools] == ["A", "B"]
        assert requests[1].url.params["cursor"] == "c2"

    async def test_a_failed_listing_is_composio_unavailable(self):
        toolkits = ComposioToolkits(
            "ak_test", transport=httpx.MockTransport(lambda _request: httpx.Response(503))
        )

        with pytest.raises(ComposioUnavailableError):
            await toolkits.read_only_tools("slack")

    def test_an_app_that_fits_offers_every_read_only_tool(self):
        tools = [AppTool(f"T{n}", "x" * 900, important=n == 0) for n in range(40)]

        preview = composio._preview(tools)

        assert [item["name"] for item in preview] == [f"T{n}" for n in range(40)]
        assert set(preview[0]) == {"name", "description"}
        assert len(preview[0]["description"]) == 500

    def test_every_offered_tool_can_be_switched_off(self):
        # ``disabled_tools`` holds at most MAX_DISABLED_TOOLS names.
        assert composio._MAX_APP_TOOLS <= MAX_DISABLED_TOOLS

    def test_a_large_app_offers_only_its_important_tools(self):
        # Every listed schema is in the model's context on every step.
        tools = [AppTool(f"T{n}", "d", important=n % 10 == 0) for n in range(300)]

        preview = composio._preview(tools)

        assert [item["name"] for item in preview] == [f"T{n}" for n in range(0, 300, 10)]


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
        assert (
            "(composio_toolkit IS NULL) = (url IS NOT NULL)"
            in (checks["ck_mcp_server_catalog_one_source"])
        )
        assert MCPServerCatalogEntry.__table__.c.composio_toolkit.unique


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


def test_the_preview_round_trips_as_json():
    # ``tools_preview`` is JSONB; the worker reads ``name`` from each item.
    preview = composio._preview([AppTool("GITHUB_GET_A_PULL_REQUEST", "Get a PR.", True)])

    assert json.loads(json.dumps(preview)) == [
        {"name": "GITHUB_GET_A_PULL_REQUEST", "description": "Get a PR."}
    ]
