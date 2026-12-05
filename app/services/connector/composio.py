"""Connectors whose tools come from a Composio app: authorizing one, and
choosing what it may do.

Authorizing is the shared Composio flow (:mod:`app.services.composio_grants`)
with this Connector as its slot; what is the Connector's own is listing the
app's tools before the grant is recorded — a grant whose tools cannot be
listed is of no use yet, and is not kept.

**Read-only.** Only an app's tools that Composio tags read-only, and not
destructive or deprecated, are offered (:func:`_offered_tools`); that list
is ``tools_preview``, and the worker exposes nothing outside it. What an
agent reads may have been written by someone else, and must not be able to
steer it into writing, sending or deleting anything.

A grant a change put out of use — replaced by a re-authorization, or
released by a disconnect or a delete — is revoked after the change commits.
"""

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import release_connection
from app.errors import (
    ConnectorAppUnavailableError,
    ConnectorAuthorizationExpiredError,
    ConnectorAuthorizationIncompleteError,
    ConnectorAuthorizationSupersededError,
    ConnectorCatalogEntryNotFoundError,
    ConnectorNotFoundError,
    OAuthNotConfiguredError,
)
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.composio.toolkits import AppTool, ComposioToolkits
from app.models.mcp_server import MCPServer
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.services import composio_grants
from app.services.composio import composio_toolkits, composio_user_id
from app.services.composio_grants import Refusals, Slot
from app.services.mcp.authorization import Defer
from config import settings

# A tool's description as the preview keeps it — the probe's bound.
_MAX_DESCRIPTION_CHARS = 500
# Every offered tool's schema enters the model's context on every step of a
# turn, so an app offers at most this many: the ones Composio marks important
# first, then the rest in its order. Read-only counts, important among them:
# Drive 40 (25), Docs 9 (3), Sheets 17 (13), Calendar 19 (8), Slides 3 (2),
# Tasks 5 (0), Slack 72 (21), GitHub 693 (39), Jira 115 (39), Confluence 45
# (30) — so most apps fit whole, and the rest keep their essentials and fill
# the cap. Well under ``MAX_DISABLED_TOOLS``, so the user can still switch
# off any of them.
_MAX_APP_TOOLS = 64


def offered() -> bool:
    """Whether this deployment offers Composio apps: it needs the key, and a
    page for the user to come back to — without one an authorization could
    be started and never finished."""
    return bool(settings.composio_api_key and settings.connector_authorization_return_url)


_REFUSALS = Refusals(
    unavailable=ConnectorAppUnavailableError,
    expired=ConnectorAuthorizationExpiredError,
    incomplete=ConnectorAuthorizationIncompleteError,
    superseded=ConnectorAuthorizationSupersededError,
)


def _slot(connector_id: int, user_id: int) -> Slot:
    """What a Connector's grant is for: one per Connector, so a second
    attempt replaces the first."""
    return Slot(
        key=f"connector:{connector_id}", owner_id=composio_user_id(user_id), refusals=_REFUSALS
    )


def _require_offered() -> None:
    if not offered():
        raise OAuthNotConfiguredError("Composio apps are not set up on this deployment")


def _toolkits() -> ComposioToolkits:
    _require_offered()
    toolkits = composio_toolkits()
    if toolkits is None:
        raise AssertionError("composio_api_key is set, so the listing exists")
    return toolkits


def _toolkit(connector: MCPServer) -> str:
    """The app ``connector`` reads. Every caller holds a Composio row; one
    without an app is a bug, not a request to refuse."""
    if connector.composio_toolkit is None:
        raise AssertionError(f"Connector {connector.id} is not a Composio app")
    return connector.composio_toolkit


async def begin_authorization(db: AsyncSession, redis: aioredis.Redis, connector: MCPServer) -> str:
    """Start a grant for ``connector``'s app; returns the consent page to
    send the user to. Releases the connection.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorCatalogEntryNotFoundError: the app is no longer in the
            catalog, which is where its auth config lives.
        ConnectorAppUnavailableError: Composio could not be reached.
    """
    _require_offered()
    toolkit = _toolkit(connector)
    # By app rather than by ``catalog_id``: an unpublished entry still
    # authorizes the Connectors already made from it, and the config is the
    # app's, not the entry's.
    auth_config_id = await db.scalar(
        select(MCPServerCatalogEntry.composio_auth_config_id).where(
            MCPServerCatalogEntry.composio_toolkit == toolkit
        )
    )
    if auth_config_id is None:
        raise ConnectorCatalogEntryNotFoundError(
            f"no catalog entry offers the Composio app {toolkit!r}"
        )
    slot = _slot(connector.id, connector.user_id)
    return_url = f"{settings.connector_authorization_return_url}?connector={connector.id}"
    await release_connection(db)
    return await composio_grants.begin(
        redis, slot, auth_config_id=auth_config_id, return_url=return_url
    )


async def finish_authorization(
    db: AsyncSession, redis: aioredis.Redis, connector: MCPServer, *, defer: Defer
) -> MCPServer:
    """Take the grant ``connector`` is waiting for, list the app's tools,
    and make it the Connector's; returns the row, committed. The grant it
    replaced is revoked through ``defer`` — after the commit.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorAuthorizationExpiredError: no grant is in progress, or the
            Connector stopped waiting for it — disconnected meanwhile.
        ConnectorAuthorizationSupersededError: a newer attempt replaced it.
        ConnectorAuthorizationIncompleteError: the provider granted nothing.
        ConnectorNotFoundError: the Connector was deleted meanwhile.
        ConnectorAppUnavailableError: Composio could not be reached, or
            answered for someone else.
    """
    toolkits = _toolkits()
    connector_id, user_id, toolkit = connector.id, connector.user_id, _toolkit(connector)
    slot = _slot(connector_id, user_id)
    # Composio answers next, for as long as it takes; the row is re-read
    # under a lock before anything is written to it.
    await release_connection(db)
    async with composio_grants.finishing(redis, slot) as grant:
        try:
            tools = _offered_tools(await toolkits.tools(toolkit, read_only=True))
        except ComposioUnavailableError as error:
            raise ConnectorAppUnavailableError(str(error)) from error
        # ``populate_existing`` so the row is the one read under the lock,
        # not the identity map's copy from before Composio answered.
        locked = await db.get(MCPServer, connector_id, with_for_update=True, populate_existing=True)
        if locked is None or locked.user_id != user_id:
            raise ConnectorNotFoundError("Connector not found.")
        await grant.still_awaited(redis)
        replaced = locked.composio_account_id
        locked.composio_account_id = grant.account_id
        locked.composio_user_id = slot.owner_id
        locked.connected = True
        # A new grant is what both flags were asking for.
        locked.oauth_reauthorization_required = False
        locked.last_connect_failed = False
        apply_tools(locked, tools)
        await db.commit()
    if replaced is not None:
        defer(composio_grants.revoke, replaced)
    return locked


async def list_tools(connector: MCPServer) -> list[dict[str, str]]:
    """The tools the app offers as they stand now, for :func:`apply_tools`.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorAppUnavailableError: Composio could not be reached.
    """
    try:
        return _offered_tools(await _toolkits().tools(_toolkit(connector), read_only=True))
    except ComposioUnavailableError as error:
        raise ConnectorAppUnavailableError(str(error)) from error


def apply_tools(connector: MCPServer, tools: list[dict[str, str]]) -> None:
    """Make ``tools`` the Connector's preview — and so the worker's
    allowlist."""
    connector.tools_preview = tools
    connector.tool_count = len(tools)


async def release(
    db: AsyncSession, redis: aioredis.Redis, connector: MCPServer, *, defer: Defer
) -> None:
    """Give up the grant ``connector`` holds, and stop waiting for any in
    progress. The revocations run through ``defer`` — after the response,
    so after the change commits. Inert for a Connector that is not a
    Composio app.

    The held grant is read under the row lock, not off ``connector``: a
    finish holding that lock may be about to record a newer grant, and the
    one to revoke is whichever the row names once it lets go. Taken before
    the awaited key is cleared, a finish that has not reached the lock yet
    then finds nothing awaited and lands nothing.
    """
    if connector.composio_toolkit is None:
        return
    held = await db.scalar(
        select(MCPServer.composio_account_id).where(MCPServer.id == connector.id).with_for_update()
    )
    pending = await composio_grants.release(redis, _slot(connector.id, connector.user_id))
    for account_id in (pending, held):
        if account_id is not None:
            defer(composio_grants.revoke, account_id)
    connector.composio_account_id = None
    connector.composio_user_id = None


def _offered_tools(tools: list[AppTool]) -> list[dict[str, str]]:
    """Of an app's ``tools``, the ones an agent is offered, in
    ``tools_preview``'s shape — the probe's ``{"name", "description"}``:
    only those that read and neither destroy nor are deprecated, at most
    ``_MAX_APP_TOOLS``, important ones first."""
    readable = [
        tool for tool in tools if tool.read_only and not tool.destructive and not tool.deprecated
    ]
    # Stable, so each group keeps Composio's order.
    readable.sort(key=lambda tool: not tool.important)
    return [
        {"name": tool.slug, "description": tool.description[:_MAX_DESCRIPTION_CHARS]}
        for tool in readable[:_MAX_APP_TOOLS]
    ]
