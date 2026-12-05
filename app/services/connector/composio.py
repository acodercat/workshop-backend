"""Connectors whose tools come from a Composio app: authorizing one, and
choosing what it may do.

Authorizing takes two requests around a visit to the app's consent page,
like a mailbox's (:mod:`app.services.mail.accounts`).
:func:`begin_authorization` starts a grant and remembers, in Redis, which
one this Connector is waiting for; :func:`finish_authorization`, called
when the user comes back, takes it, reads it back, lists the app's tools
and records the grant. Nothing the browser brings back is trusted: the
grant is the one this Connector started last, and Composio is asked whose
it is.

Two keys per Connector, because a finish and the changes that end an
authorization meet at different moments. The *pending* key is taken as a
finish starts, so a replayed return finds nothing. The *awaited* key
outlives that, and is what :func:`release` — disconnecting, deleting —
clears: a finish re-reads it under the row lock just before writing, so an
authorization the Connector stopped waiting for while the user was at the
provider, or one a newer attempt replaced, lands nothing.

**Read-only.** Only an app's tools that Composio tags read-only, and not
destructive or deprecated, are offered (:func:`_offered_tools`); that list
is ``tools_preview``, and the worker exposes nothing outside it. What an
agent reads may have been written by someone else, and must not be able to
steer it into writing, sending or deleting anything.

**No grant is left behind**, as with mailboxes: one that will not become
the Connector's is revoked here; one a change put out of use — replaced by
a re-authorization, or released by a disconnect or a delete — is revoked
after the change commits.
"""

import logging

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
from app.integrations.composio.accounts import ComposioAccounts
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.composio.toolkits import AppTool, ComposioToolkits
from app.models.mcp_server import MCPServer
from app.models.mcp_server_catalog import MCPServerCatalogEntry
from app.services.composio import composio_accounts, composio_toolkits, composio_user_id
from app.services.mcp.authorization import Defer
from config import settings

logger = logging.getLogger(__name__)

# Longer than a user takes at a consent page; the same as a mailbox's.
_PENDING_TTL_SECONDS = 600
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


def _pending_key(connector_id: int) -> str:
    """The grant this Connector's next finish takes. One per Connector: a
    second attempt replaces the first, so finishing takes the one started
    last."""
    return f"connector_composio_authorization:{connector_id}"


def _awaited_key(connector_id: int) -> str:
    """The grant this Connector is waiting for, until it stops waiting."""
    return f"connector_composio_awaited:{connector_id}"


def _stored_account_id(stored: object) -> str | None:
    """An account id as Redis hands it back (see ``mail.accounts``)."""
    if stored is None:
        return None
    return stored.decode() if isinstance(stored, bytes) else str(stored)


def _services() -> tuple[ComposioAccounts, ComposioToolkits]:
    accounts, toolkits = composio_accounts(), composio_toolkits()
    if not offered() or accounts is None or toolkits is None:
        raise OAuthNotConfiguredError("Composio apps are not set up on this deployment")
    return accounts, toolkits


def _toolkit(connector: MCPServer) -> str:
    """The app ``connector`` reads. Every caller holds a Composio row; one
    without an app is a bug, not a request to refuse."""
    if connector.composio_toolkit is None:
        raise AssertionError(f"Connector {connector.id} is not a Composio app")
    return connector.composio_toolkit


async def begin_authorization(db: AsyncSession, redis: aioredis.Redis, connector: MCPServer) -> str:
    """Start a grant for ``connector``'s app; returns the consent page to
    send the user to. An attempt this replaces is revoked: finished late in
    another tab, it would otherwise be a grant nothing names. Releases the
    connection.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorCatalogEntryNotFoundError: the app is no longer in the
            catalog, which is where its auth config lives.
        ConnectorAppUnavailableError: Composio could not be reached.
    """
    accounts, _ = _services()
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
    connector_id, owner = connector.id, composio_user_id(connector.user_id)
    return_url = f"{settings.connector_authorization_return_url}?connector={connector_id}"
    await release_connection(db)
    try:
        link = await accounts.link(owner, auth_config_id, return_url)
    except ComposioUnavailableError as error:
        raise ConnectorAppUnavailableError(str(error)) from error
    superseded = _stored_account_id(
        await redis.set(
            _pending_key(connector_id), link.account_id, ex=_PENDING_TTL_SECONDS, get=True
        )
    )
    await redis.set(_awaited_key(connector_id), link.account_id, ex=_PENDING_TTL_SECONDS)
    if superseded is not None:
        await revoke(superseded)
    return link.authorization_url


async def finish_authorization(
    db: AsyncSession, redis: aioredis.Redis, connector: MCPServer, *, defer: Defer
) -> MCPServer:
    """Take the grant ``connector`` is waiting for, check it, list the app's
    tools, and make it the Connector's; returns the row, committed. The
    grant it replaced is revoked through ``defer`` — after the commit.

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
    accounts, toolkits = _services()
    connector_id, user_id, toolkit = connector.id, connector.user_id, _toolkit(connector)
    # Taken, not read: the same return replayed — a reload, a second tab —
    # finds nothing to finish.
    account_id = _stored_account_id(await redis.getdel(_pending_key(connector_id)))
    if account_id is None:
        raise ConnectorAuthorizationExpiredError("No authorization in progress")
    # Composio answers next, for as long as it takes; the row is re-read
    # under a lock before anything is written to it.
    await release_connection(db)
    try:
        account = await accounts.read(account_id)
    except ComposioUnavailableError as error:
        await revoke(account_id)
        raise ConnectorAppUnavailableError(str(error)) from error
    owner = composio_user_id(user_id)
    if account.owner_id != owner:
        # The id came from this Connector's own ``begin``, so this is
        # Composio misbehaving, not the user — and the grant is not ours to
        # revoke.
        logger.error("Composio account %s is not under %s", account_id, owner)
        raise ConnectorAppUnavailableError("Composio answered for another user")
    if not account.active:
        await revoke(account_id)
        raise ConnectorAuthorizationIncompleteError("The provider did not grant access")
    try:
        tools = _offered_tools(await toolkits.tools(toolkit, read_only=True))
    except ComposioUnavailableError as error:
        # Without the list the worker would expose nothing; a grant that
        # cannot be used yet is not kept.
        await revoke(account_id)
        raise ConnectorAppUnavailableError(str(error)) from error

    try:
        connector = await _locked_if_awaiting(db, redis, connector_id, user_id, account_id)
    except (
        ConnectorNotFoundError,
        ConnectorAuthorizationExpiredError,
        ConnectorAuthorizationSupersededError,
    ):
        await revoke(account_id)
        raise
    replaced = connector.composio_account_id
    connector.composio_account_id = account_id
    connector.connected = True
    # A new grant is what both flags were asking for.
    connector.oauth_reauthorization_required = False
    connector.last_connect_failed = False
    apply_tools(connector, tools)
    await db.commit()
    if replaced is not None:
        defer(revoke, replaced)
    return connector


async def _locked_if_awaiting(
    db: AsyncSession, redis: aioredis.Redis, connector_id: int, user_id: int, account_id: str
) -> MCPServer:
    """The Connector, locked until the commit, if it still waits for
    ``account_id``. ``populate_existing`` so the row is the one read under
    the lock, not the identity map's copy from before Composio answered."""
    connector = await db.get(MCPServer, connector_id, with_for_update=True, populate_existing=True)
    if connector is None or connector.user_id != user_id:
        raise ConnectorNotFoundError("Connector not found.")
    awaited = _stored_account_id(await redis.get(_awaited_key(connector_id)))
    if awaited is None:
        raise ConnectorAuthorizationExpiredError(
            "this connector is no longer waiting to be authorized; connect it again to start over"
        )
    if awaited != account_id:
        raise ConnectorAuthorizationSupersededError(
            "a newer authorization was started for this connector; finish that one instead"
        )
    return connector


async def list_tools(connector: MCPServer) -> list[dict[str, str]]:
    """The tools the app offers as they stand now, for :func:`apply_tools`.

    Raises:
        OAuthNotConfiguredError: Composio apps are not set up here.
        ConnectorAppUnavailableError: Composio could not be reached.
    """
    _, toolkits = _services()
    try:
        return _offered_tools(await toolkits.tools(_toolkit(connector), read_only=True))
    except ComposioUnavailableError as error:
        raise ConnectorAppUnavailableError(str(error)) from error


def apply_tools(connector: MCPServer, tools: list[dict[str, str]]) -> None:
    """Make ``tools`` the Connector's preview — and so the worker's
    allowlist."""
    connector.tools_preview = tools
    connector.tool_count = len(tools)


async def release(redis: aioredis.Redis, connector: MCPServer, *, defer: Defer) -> None:
    """Give up the grant ``connector`` holds, and stop waiting for any in
    progress. The revocations run through ``defer`` — after the response,
    so after the change commits. Inert for a Connector that is not a
    Composio app."""
    if connector.composio_toolkit is None:
        return
    pending = _stored_account_id(await redis.getdel(_pending_key(connector.id)))
    # What a finish already past taking the pending key checks before it
    # writes: with this gone, that finish lands nothing.
    await redis.delete(_awaited_key(connector.id))
    for account_id in (pending, connector.composio_account_id):
        if account_id is not None:
            defer(revoke, account_id)
    connector.composio_account_id = None


async def revoke(account_id: str) -> None:
    """Revoke a grant no Connector names. Best effort: an account left at
    Composio reads nothing of ours — no row names it, so no turn is handed
    it — and is logged for cleanup."""
    accounts = composio_accounts()
    if accounts is None:
        return
    try:
        await accounts.revoke(account_id)
    except ComposioUnavailableError as error:
        logger.warning("Could not revoke Composio account %s: %s", account_id, error)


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
